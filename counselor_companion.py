#!/usr/bin/env python3
"""Counselor Companion — il PONTE addon↔server (Fase 1 MVP).

L'addon WoW non ha rete: scrive un envelope JSON nelle SavedVariables
(CounselorDB.payload) al logout/`/reload`. Questo companion fa file-watch su quel
file, estrae il JSON e lo carica su https://counselor.jeevesaicloud.com/v1/ingest.
Autenticazione: la prima volta usa il pairing-code presente nell'envelope → il
server lega char+account e restituisce un char_token, che il companion salva e
riusa (header X-Char-Token) per gli upload successivi.

Solo libreria standard Python 3.9+. Nessuna dipendenza esterna.
  python3 counselor_companion.py            # avvia il watch
  python3 counselor_companion.py --once      # un solo ciclo (test)
  python3 counselor_companion.py --path <Counselor.lua>   # forza il percorso
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import platform
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import fcntl  # POSIX (macOS/Linux): lock singleton
except Exception:  # Windows
    fcntl = None

SSL_CTX: ssl.SSLContext | None = None   # impostato in main()


def build_ssl_context(insecure: bool = False) -> ssl.SSLContext:
    """Context TLS robusto: prova certifi (utile su macOS/python.org senza CA bundle),
    altrimenti i CA di sistema. --insecure solo per test locali."""
    if insecure:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    try:
        import certifi  # type: ignore
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()

SERVER = os.environ.get("COUNSELOR_SERVER", "https://counselor.jeevesaicloud.com")
# Token interno per inoltrare edit privilegiati (es. raid_comp_edit dall'addon) a /internal/*.
# Se non impostato, l'inoltro è semplicemente saltato (fire-and-forget, mai bloccante).
INTERNAL_TOKEN = os.environ.get("COUNSELOR_INTERNAL_TOKEN", "")
FROZEN = bool(getattr(sys, "frozen", False))
# Versione del binario CORRENTE. Il self-update scatta quando il server pubblica
# una versione DIVERSA (GET /v1/companion/version).
COMPANION_VERSION = "1.1.33"
_ADDON_VER_SEEN = None   # versione addon installata (dal .toc) — per X-Addon-Version su ingest (monitoraggio)
LABEL = "com.jeeves.counselor-companion"         # macOS LaunchAgent label
WIN_RUN_VALUE = "CounselorCompanion"             # nome valore nel registro Windows
POLL_S = 10
# Round-trip statistiche: dopo il sync scarichiamo /v1/snapshot e lo scriviamo nella
# SavedVariable `CounselorSnapshot`. Il file va toccato SOLO quando WoW l'ha lasciato
# "a riposo" (non lo sta riscrivendo): mtime piu' vecchio di questa soglia. Vedi NOTA TIMING.
SNAPSHOT_REST_S = 20
# Refresh PERIODICO dello snapshot (indipendente dal sync): ogni ~3 min ri-scarichiamo
# /v1/snapshot e lo riscriviamo nella SV, cosi' notizie/roster/disponibilita' restano
# freschi e basta UN solo /reload per vederli (prima servivano un sync + un reload).
SNAPSHOT_REFRESH_S = 180
# Armory per-giocatore: il Companion gira sull'IP RESIDENZIALE del giocatore (non bannato), quindi
# scarica la scheda-armory del PROPRIO personaggio (model 3D + render/immagine + stats) e la manda al
# server, che e' IP-bannato dall'armory. Lo fa SOLO quando l'aspetto (gear) cambia -> pochissime
# chiamate, niente rate-limit. Vedi endpoint /v1/armory/ingest.
ARMORY_FLAVOR = os.environ.get("COUNSELOR_ARMORY_FLAVOR", "forever")
ARMORY_REGION = os.environ.get("COUNSELOR_ARMORY_REGION", "eu")
ARMORY_SERVER = os.environ.get("COUNSELOR_ARMORY_SERVER", "normal")
ARMORY_GUILD_SLUG = os.environ.get("COUNSELOR_ARMORY_GUILD", "the-faceless")
ARMORY_API = "https://armorywowforever.com/api"
ARMORY_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/17.0 Safari/605.1.15")
ARMORY_MIN_INTERVAL_S = 6 * 3600   # al massimo una fetch ogni 6h per PG, anche se il gear cambia spesso
# Auto-update dell'addon: throttle reattivo — l'addon si riallinea in fretta (ogni 3 min).
ADDON_UPDATE_THROTTLE_S = 180
# Self-update del Companion: al massimo una volta ogni ~2h (throttle in state.json).
COMPANION_UPDATE_THROTTLE_S = 20 * 60   # check versione ogni 20 min (prima 2h): propagazione rapida


def _urlopen_retry(req, timeout: int = 20, tries: int = 3, base_delay: float = 0.6):
    """urlopen con RETRY + backoff esponenziale sui fallimenti TRANSITORI (rete giù, timeout, DNS,
    5xx incl. 503 della finestra di manutenzione dei deploy). Ritorna (status, bytes). Sui 4xx (errore
    client, es. 401 token) NON ritenta e rilancia subito. Rende il gateway resiliente ai blip di rete
    e alle brevi finestre di manutenzione del server, invece di perdere il ciclo. Robusto: rilancia
    solo dopo aver esaurito i tentativi (il chiamante resta in try/except nel loop crash-proof)."""
    last = None
    for i in range(max(1, tries)):
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=(SSL_CTX or build_ssl_context())) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            code = getattr(e, "code", 0) or 0
            if 500 <= code < 600 and i < tries - 1:   # server/manutenzione: ritenta
                last = e; time.sleep(base_delay * (2 ** i)); continue
            raise                                       # 4xx: inutile ritentare
        except Exception as e:                          # URLError/timeout/socket: ritenta
            last = e
            if i < tries - 1:
                time.sleep(base_delay * (2 ** i)); continue
            raise
    if last:
        raise last
    raise RuntimeError("urlopen: nessun tentativo eseguito")


def data_dir() -> str:
    """Cartella utente scrivibile per config/stato/log/binario installato.
    (Program Files su Windows e' read-only → mai scrivere accanto all'eseguibile.)"""
    sysname = platform.system()
    if sysname == "Windows":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        d = os.path.join(base, "Counselor")
    elif sysname == "Darwin":
        d = os.path.expanduser("~/Library/Application Support/Counselor")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
        d = os.path.join(base, "counselor")
    os.makedirs(d, exist_ok=True)
    return d


DATA_DIR = data_dir()
CFG_PATH = os.path.join(DATA_DIR, "config.json")
STATE_PATH = os.path.join(DATA_DIR, "state.json")
LOCK_PATH = os.path.join(DATA_DIR, "companion.lock")
LOG_PATH = os.path.join(DATA_DIR, "companion.log")
# macOS: il servizio DEVE girare da DENTRO un .app bundle (LSUIElement). NSStatusBar/NSApplication
# sono stabili solo in un'app bundle con bundle id; un binario NUDO lanciato da launchd crasha a
# livello nativo (non catturabile da Python) e/o non mostra l'icona. Teniamo un bundle GESTITO in
# DATA_DIR e il binario installato sta dentro Contents/MacOS/.
MAC_APP_DIR = os.path.join(DATA_DIR, "Counselor Companion.app")
if platform.system() == "Windows":
    # Layout onedir: exe + _internal\ nella stessa cartella, dentro DATA_DIR\counselor-companion\
    INSTALLED_BIN = os.path.join(DATA_DIR, "counselor-companion", "counselor-companion.exe")
elif platform.system() == "Darwin":
    INSTALLED_BIN = os.path.join(MAC_APP_DIR, "Contents", "MacOS", "counselor-companion")
else:
    INSTALLED_BIN = os.path.join(DATA_DIR, "counselor-companion")


def setup_logging():
    """Dirotta stdout/stderr su file (il servizio e' invisibile: niente console).
    Indispensabile su Windows --windowed dove stdout non esiste."""
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 2_000_000:
            open(LOG_PATH, "w").close()  # rotazione grezza
        f = open(LOG_PATH, "a", buffering=1, encoding="utf-8")
        sys.stdout = f
        sys.stderr = f
    except Exception:
        pass


def _msgbox(title: str, text: str):
    """Feedback all'utente senza console (usato su Windows --windowed; innocuo altrove)."""
    if platform.system() == "Windows":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, text, title, 0x40)  # MB_ICONINFORMATION
            return
        except Exception:
            pass
    print(f"{title}: {text}", flush=True)

def notify(title: str, msg: str) -> None:
    """Notifica OS best-effort, FIRE-AND-FORGET: non blocca il watch loop e non solleva MAI.
    Windows: MessageBoxW in un thread daemon (altrimenti bloccherebbe). macOS: osascript
    display notification. Linux: notify-send se presente. In ogni caso logga su file."""
    try:
        sysname = platform.system()
        if sysname == "Windows":
            def _popup():
                try:
                    import ctypes
                    # MB_ICONINFORMATION | MB_SYSTEMMODAL (resta davanti anche senza console)
                    ctypes.windll.user32.MessageBoxW(0, msg, title, 0x40 | 0x1000)
                except Exception:
                    pass
            import threading
            threading.Thread(target=_popup, daemon=True).start()
        elif sysname == "Darwin":
            import subprocess
            safe_msg = msg.replace('"', "'")
            safe_title = title.replace('"', "'")
            subprocess.Popen(
                ["osascript", "-e", f'display notification "{safe_msg}" with title "{safe_title}"'],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            import shutil
            import subprocess
            if shutil.which("notify-send"):
                subprocess.Popen(["notify-send", title, msg],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass
    try:
        print(f"[notify] {title}: {msg}", flush=True)
    except Exception:
        pass


def notify_quiet(title: str, msg: str) -> None:
    """Notifica DISCRETA e MAI bloccante: balloon dalla tray su Windows, banner di sistema su
    macOS/Linux. Niente MessageBox modale. Usata per l'avviso di aggiornamento del Companion."""
    try:
        sysname = platform.system()
        if sysname == "Windows":
            # balloon dall'icona nella tray (se presente). Se non c'e' tray, resta discreto: solo log.
            if _TRAY_ICON is not None:
                try:
                    _TRAY_ICON.notify(msg, title)
                except Exception:
                    pass
        elif sysname == "Darwin":
            # osascript e' thread-safe (evita di toccare la tray da un thread != main, cfr. AppKit)
            import subprocess
            safe_msg = msg.replace('"', "'")
            safe_title = title.replace('"', "'")
            subprocess.Popen(
                ["osascript", "-e", f'display notification "{safe_msg}" with title "{safe_title}"'],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            import shutil
            import subprocess
            if shutil.which("notify-send"):
                subprocess.Popen(["notify-send", "-t", "8000", title, msg],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass
    try:
        print(f"[notify] {title}: {msg}", flush=True)
    except Exception:
        pass


_LOCK_FH = None  # mantiene aperto il file-handle del lock per tutta la vita del processo


_WIN_MUTEX = None  # mantiene vivo l'handle del mutex Windows per tutta la vita del processo


def acquire_singleton() -> bool:
    """Garantisce una sola istanza drenante (evita doppioni se l'utente lancia a mano o se lo
    scheduled-task di self-heal rilancia mentre gira gia'). True se abbiamo il lock, False se
    e' gia' in esecuzione (la seconda istanza esce senza toccare la prima)."""
    global _LOCK_FH, _WIN_MUTEX
    if fcntl is None:
        # Windows: named mutex di sessione. Se esiste gia' -> un'altra istanza e' viva.
        try:
            import ctypes
            ERROR_ALREADY_EXISTS = 183
            _WIN_MUTEX = ctypes.windll.kernel32.CreateMutexW(None, False, "CounselorCompanionSingleton")
            if ctypes.windll.kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
                return False  # istanza gia' attiva: la nuova deve uscire (no-op, non uccide la prima)
            return True
        except Exception:
            return True  # in caso di errore non blocchiamo l'avvio
    try:
        _LOCK_FH = open(LOCK_PATH, "w")
        fcntl.flock(_LOCK_FH.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _LOCK_FH.write(str(os.getpid()))
        _LOCK_FH.flush()
        return True
    except Exception:
        return False


# ---------- config/state ----------
def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return dict(default)


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def _set_stop(val):
    """stop_requested: 'Esci' dal tray lo setta, un lancio manuale lo azzera."""
    st = load_json(STATE_PATH, {})
    st["stop_requested"] = bool(val)
    save_json(STATE_PATH, st)


def _stop_requested():
    return bool(load_json(STATE_PATH, {}).get("stop_requested"))


def _cfg_wow_root():
    """Cartella WoW scelta a mano dall'utente (dialog Windows), persistita in cfg['wow_root'].
    Lista con 0 o 1 elemento (solo se la cartella esiste ancora). Mai solleva."""
    try:
        c = load_json(CFG_PATH, {})
        wr = c.get("wow_root")
        return [wr] if wr and os.path.isdir(wr) else []
    except Exception:
        return []


def _battlenet_roots():
    """Cartelle candidate di WoW ricavate dalla config di Battle.net (hint diretto del path).
    NB: WoW Forever e' un client privato che spesso NON passa da Battle.net -> puo' non esserci;
    e' un suggerimento extra, la scansione disco resta la rete di sicurezza. Mai solleva."""
    out = []
    try:
        sysname = platform.system()
        cfgs = []
        if sysname == "Windows":
            ad = os.environ.get("APPDATA")
            if ad:
                cfgs.append(os.path.join(ad, "Battle.net", "Battle.net.config"))
        elif sysname == "Darwin":
            cfgs.append(os.path.expanduser("~/Library/Application Support/Battle.net/Battle.net.config"))
        else:
            cfgs.append(os.path.expanduser("~/.config/Battle.net/Battle.net.config"))
        for cf in cfgs:
            if not os.path.isfile(cf):
                continue
            try:
                with open(cf, "r", encoding="utf-8", errors="ignore") as f:
                    data = json.load(f)
            except Exception:
                continue
            paths = set()

            def _walk(o):
                if isinstance(o, dict):
                    for k, v in o.items():
                        if isinstance(v, str) and ("install" in str(k).lower()) and ((":\\" in v) or v.startswith("/")):
                            paths.add(v)
                        else:
                            _walk(v)
                elif isinstance(o, list):
                    for v in o:
                        _walk(v)
            _walk(data)
            for p in paths:
                out.append(p)                                  # puo' essere gia' la cartella di gioco
                out.append(os.path.join(p, "World of Warcraft"))  # oppure la parent d'installazione
    except Exception:
        pass
    seen, res = set(), []
    for r in out:
        try:
            if r and r not in seen and os.path.isdir(r):
                seen.add(r)
                res.append(r)
        except Exception:
            pass
    return res


def _win_wow_roots():
    """Root candidate di WoW su Windows, incluse installazioni NON standard: scandisce le
    lettere di drive C..H (radice + Program Files / Program Files (x86)) per i nomi-cartella
    noti, piu' Desktop/Downloads dell'utente e la cartella Public."""
    names = ["World of Warcraft", r"Games\World of Warcraft", "WoW", "WoWForever", "Forever"]
    bases = []
    for c in range(ord("C"), ord("H") + 1):
        d = chr(c) + ":\\"
        bases += [d, d + "Program Files", d + "Program Files (x86)"]
    for env in ("USERPROFILE", "PUBLIC"):
        b = os.environ.get(env)
        if b:
            bases += [os.path.join(b, "Desktop"), os.path.join(b, "Downloads"), b]
    roots, seen = [], set()
    for base in bases:
        for nm in names:
            r = os.path.join(base, nm)
            if r not in seen:
                seen.add(r); roots.append(r)
    return roots


def _linux_wow_roots(home):
    """Root candidate di WoW su Linux: wine standard + Steam/Proton (compatdata: ogni
    prefix pfx/drive_c e' una mini-installazione Windows), Lutris (~/Games) e
    Steam Flatpak/snap. Copre WoW avviato via Battle.net in Proton."""
    out = [home + "/.wine/drive_c/Program Files (x86)/World of Warcraft",
           home + "/.wine/drive_c/Program Files/World of Warcraft"]
    steamapps = [home + "/.steam/steam/steamapps",
                 home + "/.local/share/Steam/steamapps",
                 home + "/.steam/debian-installation/steamapps",
                 home + "/.var/app/com.valvesoftware.Steam/.local/share/Steam/steamapps",
                 home + "/snap/steam/common/.local/share/Steam/steamapps"]
    for sa in steamapps:
        try:
            out += glob.glob(os.path.join(sa, "compatdata", "*", "pfx", "drive_c",
                                          "Program Files*", "World of Warcraft*"))
            out += glob.glob(os.path.join(sa, "compatdata", "*", "pfx", "drive_c",
                                          "users", "steamuser", "*", "World of Warcraft*"))
        except Exception:
            pass
    for g in glob.glob(os.path.join(home, "Games", "*")) + \
             glob.glob(os.path.join(home, ".local", "share", "lutris", "*")):
        try:
            out += glob.glob(os.path.join(g, "drive_c", "Program Files*", "World of Warcraft*"))
            if "warcraft" in g.lower() or "wow" in os.path.basename(g).lower():
                out.append(g)
        except Exception:
            pass
    return out


def _linux_steamapps_dirs(home):
    """Le steamapps root da usare anche nella scansione disco (i figli .steam/.local
    vengono saltati dal prune dei file nascosti, quindi vanno esplorati da qui)."""
    return [home + "/.steam/steam/steamapps",
            home + "/.local/share/Steam/steamapps",
            home + "/.steam/debian-installation/steamapps",
            home + "/.var/app/com.valvesoftware.Steam/.local/share/Steam/steamapps",
            home + "/snap/steam/common/.local/share/Steam/steamapps"]


def autodetect_paths(cfg=None):
    """Tutti i Counselor.lua sotto le installazioni WoW note (qualsiasi flavor)."""
    home = os.path.expanduser("~")
    pats = []
    sysname = platform.system()
    # La flavor e' un wildcard: WoW Forever usa _forever_ (flavor 'wowf'), ma copriamo
    # anche _classic_era_/_retail_ ecc. senza doverli elencare.
    if sysname == "Darwin":
        roots = ["/Applications/World of Warcraft",
                 home + "/Applications/World of Warcraft"]
    elif sysname == "Windows":
        roots = _win_wow_roots()
    else:  # Linux / wine / proton
        roots = _linux_wow_roots(home)
    # cartella scelta a mano dall'utente (sempre, qualunque OS) + hint da Battle.net
    if cfg and cfg.get("wow_root"):
        roots = [cfg["wow_root"]] + roots
    roots += _cfg_wow_root()
    roots += _battlenet_roots()

    def _glob_roots(rs):
        out = []
        for base in rs:
            try:
                out += glob.glob(os.path.join(base, "*", "WTF", "Account", "*", "SavedVariables", "Counselor.lua"))
            except Exception:
                pass
        return out
    found = _glob_roots(roots)
    if not found:
        # Percorso non standard: scansione disco (una volta) e riprova con la root trovata.
        _disk_scan_cached()
        found += _glob_roots(_cfg_wow_root())
    return sorted(set(found))


def _ask_directory(title: str):
    """Dialog di selezione cartella su Windows. Ritorna il path scelto o None. Prova prima
    tkinter.filedialog, poi SHBrowseForFolderW via ctypes. Non solleva MAI."""
    try:
        import tkinter
        from tkinter import filedialog
        root = tkinter.Tk()
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        d = filedialog.askdirectory(title=title)
        root.destroy()
        if d:
            return d
    except Exception:
        pass
    try:
        import ctypes
        from ctypes import wintypes
        shell32 = ctypes.windll.shell32
        ole32 = ctypes.windll.ole32

        class BROWSEINFO(ctypes.Structure):
            _fields_ = [
                ("hwndOwner", wintypes.HWND),
                ("pidlRoot", ctypes.c_void_p),
                ("pszDisplayName", ctypes.c_wchar_p),
                ("lpszTitle", ctypes.c_wchar_p),
                ("ulFlags", wintypes.UINT),
                ("lpfn", ctypes.c_void_p),
                ("lParam", wintypes.LPARAM),
                ("iImage", ctypes.c_int),
            ]

        ole32.CoInitialize(None)
        disp = ctypes.create_unicode_buffer(260)
        bi = BROWSEINFO()
        bi.hwndOwner = None
        bi.pidlRoot = None
        bi.pszDisplayName = ctypes.cast(disp, ctypes.c_wchar_p)
        bi.lpszTitle = title
        bi.ulFlags = 0x00000040 | 0x00000010   # BIF_NEWDIALOGSTYLE | BIF_RETURNONLYFSDIRS
        pidl = shell32.SHBrowseForFolderW(ctypes.byref(bi))
        if pidl:
            path_buf = ctypes.create_unicode_buffer(260)
            ok = shell32.SHGetPathFromIDListW(pidl, path_buf)
            try:
                ole32.CoTaskMemFree(pidl)
            except Exception:
                pass
            if ok:
                return path_buf.value
    except Exception:
        pass
    return None


def prompt_wow_folder_once(state, cfg) -> None:
    """Se su Windows WoW non e' stato trovato, chiede UNA sola volta all'utente di selezionare
    la cartella (dialog), gate via state['wow_folder_prompted']. Salva il path in cfg['wow_root'].
    Se l'utente annulla, NON ripropone il dialog ma l'autodetect continua a ritentare ai giri
    successivi. Mai bloccante oltre il dialog, mai solleva."""
    try:
        if platform.system() != "Windows":
            return
        if cfg.get("wow_root"):
            return
        if state.get("wow_folder_prompted"):
            return
        chosen = _ask_directory("Seleziona la cartella di World of Warcraft (Forever)")
        state["wow_folder_prompted"] = True
        save_json(STATE_PATH, state)
        if chosen and os.path.isdir(chosen):
            cfg["wow_root"] = chosen
            save_json(CFG_PATH, cfg)
            print(f"[detect] cartella WoW scelta dall'utente: {chosen}", flush=True)
    except Exception as e:
        try:
            print(f"[detect] prompt cartella fallito: {e}", flush=True)
        except Exception:
            pass


# ---------- parsing SavedVariables ----------
def _unescape_lua(s: str) -> str:
    """Decodifica un letterale-stringa Lua (contenuto tra le virgolette) → stringa reale."""
    out, i, n = [], 0, len(s)
    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n:
            nx = s[i + 1]
            if nx == "n": out.append("\n"); i += 2
            elif nx == "t": out.append("\t"); i += 2
            elif nx == "r": out.append("\r"); i += 2
            elif nx == '"': out.append('"'); i += 2
            elif nx == "\\": out.append("\\"); i += 2
            elif nx.isdigit():
                j = i + 1; dig = ""
                while j < n and len(dig) < 3 and s[j].isdigit():
                    dig += s[j]; j += 1
                out.append(chr(int(dig))); i = j
            else:
                out.append(nx); i += 2
        else:
            out.append(ch); i += 1
    return "".join(out)


def extract_payload(text: str):
    """Estrae la stringa CounselorDB.payload (JSON) dal file SavedVariables e la parsa."""
    key = '["payload"]'
    k = text.find(key)
    if k < 0:
        return None
    eq = text.find("=", k)
    q = text.find('"', eq)
    if eq < 0 or q < 0:
        return None
    # scorre fino alla virgoletta di chiusura NON escapata
    i = q + 1
    while i < len(text):
        if text[i] == "\\":
            i += 2; continue
        if text[i] == '"':
            break
        i += 1
    literal = text[q + 1:i]
    try:
        return json.loads(_unescape_lua(literal))
    except Exception as e:
        print(f"[warn] JSON non parsabile: {e}")
        return None


# ---------- armory per-giocatore (fetch residenziale, solo al cambio gear) ----------
def _armory_get(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": ARMORY_UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20, context=(SSL_CTX or build_ssl_context())) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _armory_resolve_fullname(first: str):
    """Nome-Reame completo del PG dal roster di gilda ('Kallimaco' -> ('Kallimaco-Brutallus','normal'))."""
    url = (f"{ARMORY_API}/guild/{ARMORY_FLAVOR}/{ARMORY_REGION}/{ARMORY_SERVER}/"
           f"{ARMORY_GUILD_SLUG}?lang=it")
    data = _armory_get(url)
    f = (first or "").strip().lower()
    for m in data.get("members") or []:
        nm = (m.get("name") or "")
        toks = nm.split()
        if toks and toks[0].lower() == f:
            return nm.replace(" ", "-"), (m.get("server") or ARMORY_SERVER)
    return None, ARMORY_SERVER


def _gear_sig(payload: dict) -> str:
    try:
        ids = sorted(str(g.get("item_id")) for g in (payload.get("gear") or []) if g.get("item_id"))
        return hashlib.sha256((",".join(ids)).encode("utf-8")).hexdigest()[:16]
    except Exception:
        return ""


def push_own_armory(payload: dict, char_token: str | None, state: dict) -> None:
    """Scarica (IP residenziale) la scheda-armory del PROPRIO personaggio e la manda al server, SOLO
    se il gear e' cambiato dall'ultima volta (o mai inviata) e non piu' di una volta ogni
    ARMORY_MIN_INTERVAL_S. Best-effort: non solleva MAI, non blocca il sync."""
    try:
        if not char_token:
            return
        ch = payload.get("character") or {}
        first = (ch.get("name") or "").strip()
        if not first:
            return
        key = char_key(payload)
        sig = _gear_sig(payload)
        st = state.setdefault("armory_push", {})
        rec = st.get(key) or {}
        now = time.time()
        if rec.get("sig") == sig and (now - float(rec.get("ts") or 0)) < ARMORY_MIN_INTERVAL_S:
            return  # aspetto invariato e gia' inviato di recente: NESSUNA chiamata all'armory
        full, srv = _armory_resolve_fullname(first)
        full = full or first
        url = (f"{ARMORY_API}/character/{ARMORY_FLAVOR}/{ARMORY_REGION}/"
               f"{urllib.parse.quote(srv)}/{urllib.parse.quote(full)}?lang=it")
        data = _armory_get(url)
        if not (isinstance(data, dict) and data.get("name")):
            return
        req = urllib.request.Request(
            SERVER + "/v1/armory/ingest",
            data=json.dumps({"armory": data}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Char-Token": char_token,
                     "X-Companion-Version": COMPANION_VERSION, "X-Companion-Os": _current_os()},
            method="POST")
        _urlopen_retry(req, timeout=20)
        st[key] = {"sig": sig, "ts": now}
        save_json(STATE_PATH, state)
        print(f"[armory] scheda {full} inviata (model={bool(data.get('model'))}, render={bool(data.get('render'))})")
    except Exception as e:
        print(f"[armory] fetch/invio non riuscito ({type(e).__name__}: {e})")


# ---------- upload ----------
def post_ingest(payload: dict, char_token: str | None):
    body = {
        "source": "companion",
        "character": payload.get("character") or {},
        "gear": payload.get("gear") or [],
        "quests_completed": payload.get("quests_completed"),
        "active_quests": payload.get("active_quests") or [],
        "loot": payload.get("loot") or [],
        "perf": payload.get("perf") or [],
        "perf_live": payload.get("perf_live") or [],
        # FIGHT (RAID Logs): esiti+metriche per pull dal raid leader. ERANO OMESSI QUI (come armory in
        # passato): il server riceveva perf/loot ma MAI 'fights' -> raid_fight_log sempre vuota.
        "fights": payload.get("fights") or None,
        # RELAY LFG: il gruppo aperto del gildano (CounselorDB.lfg_pub) va al sito e torna
        # nello snapshot a tutta la gilda: copertura quando il canale addon non recapita.
        "lfg_pub": payload.get("lfg_pub"),
        "guild_bank": payload.get("guild_bank") or None,
        # ARMORY RICCA (plinto 3): il blob completo (stats/professioni/reputazioni/talenti/ruolo/
        # oro/esplorazione) + le code addon. Erano OMESSI qui: il server riceveva loot/perf ma MAI
        # armory -> characters.armory/gold/role/efficiency restavano vuoti su tutta la flotta.
        "armory": payload.get("armory"),
        # drenaggio silenzioso (solo admin/superadmin lato server): borse + banca personale
        "bags": payload.get("bags") or None,
        "bank": payload.get("bank") or None,
        "reminder_deletes": payload.get("reminder_deletes") or None,
        "chat_log": payload.get("chat_log") or None,
        "jeeves_queue": payload.get("jeeves_queue") or None,
    }
    if char_token:
        headers = {"Content-Type": "application/json", "X-Char-Token": char_token}
    else:
        body["pairing_code"] = payload.get("pairing_code")
        headers = {"Content-Type": "application/json"}
    headers["X-Companion-Version"] = COMPANION_VERSION   # telemetria diagnostica (dashboard admin)
    headers["X-Companion-Os"] = _current_os()
    _av = (payload.get("character") or {}).get("addon_version") or _ADDON_VER_SEEN
    if _av:
        headers["X-Addon-Version"] = str(_av)            # monitoraggio: versione addon sempre presente
    req = urllib.request.Request(SERVER + "/v1/ingest", data=json.dumps(body).encode(),
                                 headers=headers, method="POST")
    status, raw = _urlopen_retry(req, timeout=20)         # retry/backoff sui blip di rete
    return status, json.loads(raw)


def post_raidcomp_edit(payload: dict, state: dict) -> None:
    """Inoltra al backend la COMPOSIZIONE RAID modificata in gioco.
    L'addon (sandbox) scrive `raid_comp_edit = {title,size,members:[{name,combat_role,grp}],ts}` nelle
    SavedVariables; qui lo inoltriamo a POST /internal/raidcomp/ingest col token interno, come per la banca.
    Fire-and-forget e DIFENSIVO: non deve MAI far fallire il sync. Anti-spam: inoltra solo se `ts` è più
    recente dell'ultimo già inoltrato per quella room (dedup persistito nello state)."""
    edit = payload.get("raid_comp_edit")
    if not isinstance(edit, dict) or not INTERNAL_TOKEN:
        return
    room = (str(edit.get("room") or "tfc").strip() or "tfc")
    try:
        ts = int(edit.get("ts") or 0)
    except (TypeError, ValueError):
        ts = 0
    last = state.setdefault("raidcomp_last_ts", {})
    try:
        if ts and int(last.get(room, 0)) >= ts:
            return  # già inoltrato questo ts (o uno più recente): niente spam
    except (TypeError, ValueError):
        pass
    members = []
    for m in (edit.get("members") or []):
        if not isinstance(m, dict):
            continue
        members.append({"name": m.get("name"), "combat_role": m.get("combat_role") or m.get("role"),
                        "grp": m.get("grp"), "cls": m.get("cls"),
                        "level": m.get("level"), "note": m.get("note")})
    body = {"room": room, "title": edit.get("title"), "size": edit.get("size"), "members": members}
    try:
        req = urllib.request.Request(
            SERVER + "/internal/raidcomp/ingest", data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "X-Internal-Token": INTERNAL_TOKEN}, method="POST")
        with urllib.request.urlopen(req, timeout=15, context=SSL_CTX) as r:
            r.read()
        last[room] = ts
        save_json(STATE_PATH, state)
        print(f"[ok] raid comp in-game inoltrata · {len(members)} membri · room {room}")
    except Exception as e:
        print(f"[warn] inoltro raid comp fallito: {e}")


def char_key(payload: dict) -> str:
    c = payload.get("character") or {}
    return f"{(c.get('name') or '').lower()}@{(c.get('realm') or '').lower()}"


def process_file(path: str, state: dict) -> bool:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except Exception as e:
        print(f"[warn] non leggo {path}: {e}"); return False
    digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
    seen = state.setdefault("files", {})
    unchanged = seen.get(path) == digest
    payload = extract_payload(text)
    if not payload or not (payload.get("character") or {}).get("name"):
        seen[path] = digest; save_json(STATE_PATH, state); return False
    key = char_key(payload)
    # Inoltro della composizione raid modificata in gioco (indipendente dal sync principale, mai bloccante).
    try:
        post_raidcomp_edit(payload, state)
    except Exception:
        pass
    tokens = state.setdefault("char_tokens", {})
    tok = tokens.get(key)
    if not tok:
        # Il realm a volte arriva VUOTO dall'addon (char_key = 'nome@') mentre il token e' stato
        # salvato sotto 'nome@realm': ripiega su un token con lo STESSO NOME (qualunque realm),
        # cosi' non si ricade sul pairing-code scaduto (401) e la sessione sale lo stesso.
        _nm = (key.split("@", 1)[0] or "").strip()
        if _nm:
            for _k2, _v2 in tokens.items():
                if isinstance(_v2, str) and _v2 and _k2.split("@", 1)[0] == _nm:
                    tok = _v2
                    tokens[key] = _v2   # memorizza anche sotto la chiave corrente
                    break
    # Ricorda il token per QUESTO file: serve al refresh periodico dello snapshot (sotto),
    # che tiene fresche notizie/roster/disponibilita' anche senza un nuovo sync.
    if tok:
        state.setdefault("snap_token", {})[path] = tok
    # Perf dal combat log su disco (l'addon su Forever non puo' leggerlo): calcolato
    # qui e allegato all'ingest. Robusto: mai far fallire il sync se il parsing va male.
    c = payload.get("character") or {}
    try:
        sessions = extract_perf_sessions(text)
        if not sessions and isinstance(payload.get("perf_sessions"), list):
            sessions = payload.get("perf_sessions")      # fallback: sessioni nel payload JSON
    except Exception as e:
        print(f"[perf] sessioni non leggibili: {e}")
        sessions = []
    try:
        perf = parse_combat_perf(c.get("name"), c.get("level"), state, sessions)
    except Exception as e:
        print(f"[perf] parsing combat log fallito: {e}")
        perf = []
    if perf:
        payload["perf"] = perf
    # Niente di nuovo (ne' SavedVariables ne' nuovi encounter) → non ricaricare.
    if unchanged and not perf:
        return False
    if not tok and not payload.get("pairing_code"):
        print(f"[info] {key}: nessun char_token e nessun pairing-code — incolla il codice nell'addon (/co).")
        seen[path] = digest; save_json(STATE_PATH, state); return False
    try:
        st, resp = post_ingest(payload, tok)
    except urllib.error.HTTPError as e:
        print(f"[err] ingest HTTP {e.code}: {e.read().decode()[:160]}"); return False
    except Exception as e:
        print(f"[err] ingest fallito ({e})"); return False
    if st < 300 and resp.get("char_token"):
        tokens[key] = resp["char_token"]
        perf_note = f" · perf {len(perf)}" if perf else ""
        print(f"[ok] sync {c.get('name')} L{c.get('level')} · gear {resp.get('gear_items')} · char#{resp.get('character_id')}{perf_note}")
        # Round-trip statistiche: dopo ogni sync riuscito marca lo snapshot come "da
        # scrivere" per questo file; flush_snapshot lo scrivera' quando il file sara' a riposo.
        state.setdefault("snap_pending", {})[path] = tokens[key]
        # Armory del PROPRIO PG (IP residenziale): inviata al server SOLO se il gear e' cambiato.
        push_own_armory(payload, tokens[key], state)
        seen[path] = digest; save_json(STATE_PATH, state); return True
    print(f"[err] risposta inattesa: {st} {resp}"); return False


# ---------- round-trip statistiche → SavedVariable CounselorSnapshot ----------
# NOTA TIMING (ciclo di vita delle SavedVariables di WoW):
#   • WoW CARICA l'intero file SavedVariables in memoria al LOGIN/entrata-nel-mondo
#     (e al /reload) e lo RISCRIVE da zero al LOGOUT/uscita/ /reload.
#   • Quindi una nostra scrittura su disco viene LETTA dall'addon solo al prossimo
#     login/reload, e SOPRAVVIVE solo se WoW non riscrive il file nel frattempo
#     sovrascrivendolo con la sua copia in memoria.
#   • L'addon dichiara `CounselorSnapshot` come SavedVariable (nel .toc): WoW la ricarica
#     dal file al login. Perche' la nostra scrittura venga letta e non venga schiacciata,
#     la facciamo quando il file e' "A RIPOSO" — cioe' WoW ha finito di scriverlo e non lo
#     sta toccando: mtime piu' vecchio di SNAPSHOT_REST_S. Tipicamente: dopo il logout,
#     o con WoW chiuso. Scrittura ATOMICA (tmp+os.replace) e CounselorDB sempre preservato.
#   LIMITE ONESTO: se scriviamo mentre WoW e' in esecuzione, al successivo logout WoW
#   sovrascrive il file con la sua copia in memoria e lo snapshot puo' risultare vecchio di
#   una sessione. Non possiamo rilevare in modo affidabile e cross-platform se WoW e' acceso,
#   quindi usiamo l'euristica mtime-a-riposo. In ogni caso lo snapshot e' best-effort: non
#   fa MAI fallire il sync (tutto in try/except).

def _lua_escape(s: str) -> str:
    out = []
    for ch in s:
        if ch == "\\": out.append("\\\\")
        elif ch == '"': out.append('\\"')
        elif ch == "\n": out.append("\\n")
        elif ch == "\r": out.append("\\r")
        elif ch == "\t": out.append("\\t")
        else: out.append(ch)
    return "".join(out)


def to_lua(obj, indent: int = 0) -> str:
    """Serializza un valore Python in un letterale Lua (NON JSON): stringhe fra virgolette
    con escape, numeri, bool, nil, tabelle annidate (liste → array posizionale, dict →
    [\"chiave\"]=valore). Usato per scrivere il blocco CounselorSnapshot = {...}."""
    pad, pad2 = "  " * indent, "  " * (indent + 1)
    if obj is None or isinstance(obj, bool):
        return "nil" if obj is None else ("true" if obj else "false")
    if isinstance(obj, int):
        return str(obj)
    if isinstance(obj, float):
        if obj != obj or obj in (float("inf"), float("-inf")):  # NaN/inf → 0 (Lua non li gradisce)
            return "0"
        return repr(obj)
    if isinstance(obj, str):
        return '"' + _lua_escape(obj) + '"'
    if isinstance(obj, (list, tuple)):
        if not obj:
            return "{}"
        parts = [pad2 + to_lua(v, indent + 1) + "," for v in obj]
        return "{\n" + "\n".join(parts) + "\n" + pad + "}"
    if isinstance(obj, dict):
        if not obj:
            return "{}"
        parts = [pad2 + '["' + _lua_escape(str(k)) + '"]=' + to_lua(v, indent + 1) + "," for k, v in obj.items()]
        return "{\n" + "\n".join(parts) + "\n" + pad + "}"
    return '"' + _lua_escape(str(obj)) + '"'  # fallback prudente


def strip_lua_assignment(text: str, varname: str) -> str:
    """Rimuove un assegnamento TOP-LEVEL `varname = { ... }` (bilanciando le graffe e
    rispettando le stringhe) dal testo SavedVariables. Lascia intatto tutto il resto
    (es. CounselorDB). Se non presente, ritorna il testo invariato."""
    idx = 0
    while True:
        k = text.find(varname, idx)
        if k < 0:
            return text
        line_start = text.rfind("\n", 0, k) + 1
        # dev'essere l'inizio di un assegnamento a inizio riga (non un'occorrenza dentro una stringa)
        if text[line_start:k].strip() != "":
            idx = k + len(varname); continue
        br = text.find("{", k)
        if br < 0:
            return text
        i, depth, in_str = br, 0, False
        while i < len(text):
            ch = text[i]
            if in_str:
                if ch == "\\":
                    i += 2; continue
                if ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    i += 1; break
            i += 1
        end = i
        while end < len(text) and text[end] in " \t;":
            end += 1
        if end < len(text) and text[end] == "\n":
            end += 1
        return text[:line_start] + text[end:]


def write_snapshot_to_sv(path: str, snap: dict) -> None:
    """Scrive/aggiorna il blocco `CounselorSnapshot = {...}` nel file SavedVariables
    PRESERVANDO CounselorDB (e ogni altra variabile). Scrittura ATOMICA (tmp+os.replace)."""
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    cleaned = strip_lua_assignment(text, "CounselorSnapshot")
    if cleaned and not cleaned.endswith("\n"):
        cleaned += "\n"
    out = cleaned + "CounselorSnapshot = " + to_lua(snap, 0) + "\n"
    if out == text:
        return  # niente da riscrivere: riduce l'I/O sulla cartella di installazione
    tmp = path + ".cosnap.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(out)
    os.replace(tmp, path)


def fetch_snapshot(char_token: str):
    req = urllib.request.Request(SERVER + "/v1/snapshot",
                                 headers={"X-Char-Token": char_token,
                                          "X-Companion-Version": COMPANION_VERSION,
                                          "X-Companion-Os": _current_os()}, method="GET")
    _status, raw = _urlopen_retry(req, timeout=20)   # retry/backoff sui blip di rete
    return json.loads(raw)


def flush_snapshot(path: str, state: dict) -> None:
    """Se c'e' uno snapshot pendente per `path`, lo scarica e lo scrive nel file SV — ma
    SOLO quando il file e' "a riposo" (mtime piu' vecchio di SNAPSHOT_REST_S: WoW non lo sta
    scrivendo). Best-effort: non solleva MAI, il sync non dipende da questo. Vedi NOTA TIMING."""
    pend = state.setdefault("snap_pending", {})
    tok = pend.get(path)
    if not tok:
        return
    try:
        if not os.path.exists(path):
            return
        if (time.time() - os.path.getmtime(path)) < SNAPSHOT_REST_S:
            return  # WoW ha appena scritto / sta scrivendo: attendi che sia a riposo
        snap = fetch_snapshot(tok)
        write_snapshot_to_sv(path, snap)
        # La nostra scrittura cambia il file: riallinea il digest memorizzato cosi' il
        # prossimo giro NON la scambi per una modifica di WoW e non rifaccia un sync inutile.
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                state.setdefault("files", {})[path] = hashlib.sha256(
                    f.read().encode("utf-8", "replace")).hexdigest()
        except Exception:
            pass
        pend.pop(path, None)
        save_json(STATE_PATH, state)
        g = (snap.get("guild") or {})
        print(f"[snap] CounselorSnapshot scritto · membri {g.get('members')} · "
              f"roster {len(snap.get('roster') or [])} · dps {len(snap.get('dps') or [])}")
    except urllib.error.HTTPError as e:
        print(f"[snap] HTTP {e.code} — salto, ritento al prossimo giro")
    except Exception as e:
        print(f"[snap] non scritto ({e}) — salto, ritento al prossimo giro")


# ---------- heartbeat ("civetta") → SavedVariable CounselorBeat ----------
# Il Companion scrive un timestamp nel file SV a OGNI ciclo del watch loop: segnala all'addon
# che il Companion e' VIVO e trova la cartella SavedVariables (a prescindere da pairing/sync).
# L'addon, all'ingresso nel mondo/apertura hub, legge CounselorBeat.t: se manca o e' vecchio
# (soglia ampia, vedi addon) avvisa in gioco che i dati NON si sincronizzano.
# Riusa lo STESSO meccanismo dello snapshot (strip_lua_assignment + append + scrittura atomica)
# preservando CounselorDB/CounselorSnapshot. PRESERVA l'mtime del file per NON disturbare
# l'euristica "a riposo" di flush_snapshot (basata su os.path.getmtime). Vedi NOTA TIMING sopra.

def write_beat_to_sv(path: str) -> None:
    """Scrive/aggiorna il blocco top-level `CounselorBeat = { ["t"]=<int epoch>, ["ver"]=... }`
    nel file SavedVariables PRESERVANDO ogni altra variabile (CounselorDB, CounselorSnapshot).
    Scrittura ATOMICA (tmp+os.replace). Ripristina l'mtime originale dopo la scrittura."""
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    try:
        st = os.stat(path)
    except Exception:
        st = None
    cleaned = strip_lua_assignment(text, "CounselorBeat")
    if cleaned and not cleaned.endswith("\n"):
        cleaned += "\n"
    beat = {"t": int(time.time()), "ver": COMPANION_VERSION}
    out = cleaned + "CounselorBeat = " + to_lua(beat, 0) + "\n"
    tmp = path + ".cobeat.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(out)
    os.replace(tmp, path)
    if st is not None:  # mtime preservato: flush_snapshot deve ancora poter rilevare "a riposo"
        try:
            os.utime(path, (st.st_atime, st.st_mtime))
        except Exception:
            pass


def flush_beat(path: str, state: dict) -> None:
    """Scrive il beat (heartbeat) nel file SV ad OGNI ciclo del watch loop. Indipendente dal
    pairing e dal sync: basta che il file esista. Best-effort e ROBUSTO — non solleva MAI e
    non rompe il loop. Dopo la scrittura riallinea il digest in memoria cosi' process_file NON
    scambi il nostro beat per una modifica di WoW e non rifaccia un sync inutile."""
    try:
        if not os.path.exists(path):
            return
        write_beat_to_sv(path)
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                state.setdefault("files", {})[path] = hashlib.sha256(
                    f.read().encode("utf-8", "replace")).hexdigest()
        except Exception:
            pass
    except Exception as e:
        print(f"[beat] non scritto ({e}) — salto, ritento al prossimo giro")


COMPANION_PING_THROTTLE_S = 300   # heartbeat al server ogni ~5 min


def send_ping(state: dict) -> None:
    """Heartbeat LEGGERO al server (POST /v1/companion/ping): segna il Companion 'vivo' + versione/OS
    per la dashboard di diagnostica admin. Throttle ~5 min. Richiede un char_token (collegato).
    Best-effort e ROBUSTO: non solleva MAI, non rompe il loop."""
    try:
        now = time.time()
        try:
            last = float(state.get("ping_ts") or 0)
        except Exception:
            last = 0.0
        if now - last < COMPANION_PING_THROTTLE_S:
            return
        tok = _any_char_token(state)
        if not tok:
            return   # non collegato: niente ping (nessun token da attribuire)
        state["ping_ts"] = now
        ctx = SSL_CTX or build_ssl_context()
        _hdr = {"X-Char-Token": tok, "X-Companion-Version": COMPANION_VERSION,
                "X-Companion-Os": _current_os(), "User-Agent": "CounselorCompanion"}
        if state.get("addon_ver"):
            _hdr["X-Addon-Version"] = str(state.get("addon_ver"))
        req = urllib.request.Request(
            SERVER + "/v1/companion/ping", data=b"", method="POST", headers=_hdr)
        _urlopen_retry(req, timeout=15)   # retry/backoff sui blip di rete
    except Exception:
        pass


# Link del menu tray (configurati dal web, scaricati live). Aggiornati in-memory + rebuild del menu.
_TRAY_LINKS: list = []
_TRAY_ICON = None            # riferimento all'icona pystray (per update_menu a caldo)
_TRAY_MENU_BUILDER = None    # callable che ricostruisce il menu (impostato in _start_tray)
COMPANION_LINKS_THROTTLE_S = 300


def _refresh_tray_menu() -> None:
    """Ricostruisce e aggiorna il menu della tray a caldo (best-effort)."""
    try:
        if _TRAY_ICON is not None and _TRAY_MENU_BUILDER is not None:
            _TRAY_ICON.menu = _TRAY_MENU_BUILDER()
            _TRAY_ICON.update_menu()
    except Exception:
        pass


def fetch_companion_links(state: dict) -> None:
    """Scarica i link del menu tray (GET /v1/companion/links, pubblico). Throttle ~5 min.
    Se cambiano, aggiorna il menu a caldo. Best-effort: non solleva MAI."""
    global _TRAY_LINKS
    try:
        now = time.time()
        try:
            last = float(state.get("links_ts") or 0)
        except Exception:
            last = 0.0
        if now - last < COMPANION_LINKS_THROTTLE_S:
            return
        state["links_ts"] = now
        ctx = SSL_CTX or build_ssl_context()
        req = urllib.request.Request(SERVER + "/v1/companion/links",
                                     headers={"User-Agent": "CounselorCompanion"})
        with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
            data = json.loads(r.read().decode("utf-8", "ignore")) or {}
        raw = data.get("links") or []
        new = [{"label": str(x.get("label") or ""), "url": str(x.get("url") or "")}
               for x in raw if isinstance(x, dict) and x.get("label") and x.get("url")]
        # Il menu e' DINAMICO (callable): l'aggiornamento di _TRAY_LINKS basta, pystray lo rilegge
        # alla prossima apertura sul main thread. Niente update_menu cross-thread (crash su macOS).
        _TRAY_LINKS = new
    except Exception:
        pass


# ---------- installazione come servizio di background (Mac/Windows/Linux) ----------
PLIST_PATH = os.path.expanduser(f"~/Library/LaunchAgents/{LABEL}.plist")
SYSTEMD_UNIT = os.path.expanduser("~/.config/systemd/user/counselor-companion.service")


def _service_argv():
    """Comando che l'autostart deve eseguire per far girare il servizio."""
    if FROZEN:
        return [INSTALLED_BIN, "--service"]
    return [os.path.abspath(sys.executable), os.path.abspath(__file__), "--service"]


def _heal_argv():
    """Comando del WATCHDOG periodico (autostart 'legato a WoW'): come il servizio ma con --heal,
    cosi' all'avvio si spegne subito se WoW NON e' in esecuzione (il giocatore resta libero di
    sganciarsi col gioco chiuso) e invece parte/riprende quando WoW e' aperto."""
    if FROZEN:
        return [INSTALLED_BIN, "--heal"]
    return [os.path.abspath(sys.executable), os.path.abspath(__file__), "--heal"]


def _is_wow_running() -> bool:
    """True se un client WoW e' in esecuzione. Best-effort e SICURO: in caso di dubbio o errore
    torna True (non vogliamo MAI spegnere il Companion per un rilevamento fallito). Auto-escludente:
    non confonde il Companion stesso (il cui nome contiene 'counselor', non 'warcraft/wow')."""
    try:
        sysname = platform.system()
        if sysname == "Windows":
            try:
                out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                                     creationflags=0x08000000, timeout=8).stdout.lower()
            except Exception:
                return True
            return ("wow.exe" in out or "wowclassic.exe" in out or "wowforever.exe" in out
                    or "worldofwarcraft" in out or "project-epoch" in out)
        else:
            try:
                out = subprocess.run(["ps", "-axo", "comm="], capture_output=True, text=True, timeout=8).stdout.lower()
            except Exception:
                return True
            for line in out.splitlines():
                if "counselor" in line:       # ignora il Companion stesso
                    continue
                if "warcraft" in line or "wow.exe" in line or "wowforever" in line or "project-epoch" in line:
                    return True
            return False
    except Exception:
        return True


def _mac_write_info_plist():
    """Scrive Contents/Info.plist del bundle GESTITO (LSUIElement -> app di sola barra dei menu,
    nessuna icona nel Dock) con un bundle id: condizione necessaria perche' NSStatusBar sia stabile."""
    import plistlib
    contents = os.path.join(MAC_APP_DIR, "Contents")
    os.makedirs(os.path.join(contents, "MacOS"), exist_ok=True)
    os.makedirs(os.path.join(contents, "Resources"), exist_ok=True)
    info = {
        "CFBundleName": "Counselor Companion",
        "CFBundleDisplayName": "Counselor Companion",
        "CFBundleIdentifier": LABEL,
        "CFBundleExecutable": os.path.basename(INSTALLED_BIN),
        "CFBundleVersion": COMPANION_VERSION,
        "CFBundleShortVersionString": COMPANION_VERSION,
        "CFBundlePackageType": "APPL",
        "LSMinimumSystemVersion": "10.13",
        "LSUIElement": True,
        "NSHighResolutionCapable": True,
    }
    with open(os.path.join(contents, "Info.plist"), "wb") as f:
        plistlib.dump(info, f)


def _mac_codesign_adhoc():
    """Firma AD-HOC l'intero bundle gestito: toglie l'hardened runtime (launchd ucciderebbe -9 un
    onefile hardened come servizio) e sigilla Info.plist+binario. Il .dmg distribuito resta
    firmato+notarizzato per l'apertura pulita da Gatekeeper al primo avvio."""
    try:
        import subprocess
        subprocess.run(["codesign", "--force", "--deep", "--sign", "-", MAC_APP_DIR], capture_output=True)
    except Exception:
        pass


def _ensure_installed_binary():
    """Copia il binario frozen nella posizione stabile installata (su macOS: DENTRO il .app bundle
    gestito in DATA_DIR) e, su macOS, (ri)crea Info.plist + firma ad-hoc il bundle."""
    if not FROZEN:
        return
    import shutil
    import time as _t
    src = os.path.abspath(sys.executable)
    if platform.system() == "Darwin":
        os.makedirs(os.path.dirname(INSTALLED_BIN), exist_ok=True)   # .../Contents/MacOS
    if platform.system() == "Windows":
        # ONEDIR: l'exe ha bisogno di _internal\ accanto -> copia TUTTA la cartella sorgente,
        # non solo l'exe (senza _internal l'exe muore: "Failed to load Python DLL").
        src_dir = os.path.dirname(src)
        dst_dir = os.path.dirname(INSTALLED_BIN)
        # Pulizia legacy: le installazioni ONEFILE vecchie avevano l'exe alla radice di DATA_DIR
        # (e la Run key lo rilancia a ogni boot -> "Failed to load Python DLL").
        try:
            _legacy = os.path.join(DATA_DIR, "counselor-companion.exe")
            if os.path.isfile(_legacy):
                os.remove(_legacy)
        except Exception:
            pass
        if os.path.abspath(src_dir) != os.path.abspath(dst_dir):
            os.makedirs(dst_dir, exist_ok=True)
            last = None
            for _ in range(8):   # retry: handle dei vecchi file possono tardare a rilasciarsi
                try:
                    shutil.copytree(src_dir, dst_dir, dirs_exist_ok=True)
                    last = None
                    break
                except Exception as e:
                    last = e
                    _t.sleep(0.4)
            if last is not None:
                raise last
    elif os.path.abspath(INSTALLED_BIN) != src:
        last = None
        for _ in range(8):   # retry: su Windows l'handle del vecchio exe puo' tardare a rilasciarsi
            try:
                shutil.copy2(src, INSTALLED_BIN)
                last = None
                break
            except Exception as e:
                last = e
                _t.sleep(0.4)
        if last is not None:
            raise last
        try:
            os.chmod(INSTALLED_BIN, 0o755)
        except Exception:
            pass
    if platform.system() == "Darwin":
        _mac_write_info_plist()
        _mac_codesign_adhoc()


def _write_plist_macos():
    """Scrive il LaunchAgent del WATCHDOG legato a WoW: lancia --heal (parte solo se WoW e' attivo),
    NIENTE KeepAlive (altrimenti rilancerebbe sempre), ma StartInterval=60 -> ogni minuto ricontrolla:
    se WoW e' aperto e il Companion non gira, lo avvia; se WoW e' chiuso, resta spento (sei libero).
    ProcessType 'Interactive' perche' e' un'app UI (barra dei menu)."""
    import plistlib
    os.makedirs(os.path.dirname(PLIST_PATH), exist_ok=True)
    plist = {
        "Label": LABEL,
        "ProgramArguments": _heal_argv(),
        "RunAtLoad": True,
        "KeepAlive": False,
        "StartInterval": 60,
        "ProcessType": "Interactive",
        "StandardOutPath": "/dev/null",
        "StandardErrorPath": "/dev/null",
    }
    with open(PLIST_PATH, "wb") as f:
        plistlib.dump(plist, f)


def install_macos():
    import subprocess
    _ensure_installed_binary()   # costruisce/aggiorna il .app bundle gestito
    _write_plist_macos()
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LABEL}"], capture_output=True)
    subprocess.run(["launchctl", "unload", PLIST_PATH], capture_output=True)
    r = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", PLIST_PATH], capture_output=True, text=True)
    if r.returncode != 0:
        subprocess.run(["launchctl", "load", "-w", PLIST_PATH], capture_output=True)
    subprocess.run(["launchctl", "kickstart", "-k", f"gui/{uid}/{LABEL}"], capture_output=True)


def _mac_migrate_to_bundle():
    """Migrazione una-tantum per le installazioni VECCHIE che girano dal binario NUDO: ricostruisce
    il .app bundle gestito attorno al binario in esecuzione, riscrive il LaunchAgent perche' punti
    DENTRO il bundle e lo ricarica tramite un helper DETACHED (per non auto-bootout-uccidersi).
    No-op se gia' in esecuzione dal bundle. Tutto best-effort: un errore lascia il servizio com'e'."""
    if not (FROZEN and platform.system() == "Darwin"):
        return
    try:
        cur = os.path.abspath(sys.executable)
    except Exception:
        return
    if os.path.join("Counselor Companion.app", "Contents", "MacOS") in cur:
        return  # gia' nel bundle: niente da fare
    try:
        import shutil
        import subprocess
        os.makedirs(os.path.dirname(INSTALLED_BIN), exist_ok=True)
        if os.path.abspath(INSTALLED_BIN) != cur:
            shutil.copy2(cur, INSTALLED_BIN)
            try:
                os.chmod(INSTALLED_BIN, 0o755)
            except Exception:
                pass
        _mac_write_info_plist()
        _mac_codesign_adhoc()
        _write_plist_macos()
        uid = os.getuid()
        # Helper DETACHED (start_new_session): NON e' figlio del job launchd, quindi il bootout del
        # job non lo uccide. Dopo la nostra uscita ricarica l'agent dal plist nuovo (-> bundle).
        sh = ("sleep 1; launchctl bootout gui/%d/%s 2>/dev/null; "
              "launchctl bootstrap gui/%d '%s' 2>/dev/null; "
              "launchctl kickstart -k gui/%d/%s 2>/dev/null") % (uid, LABEL, uid, PLIST_PATH, uid, LABEL)
        subprocess.Popen(["/bin/sh", "-c", sh], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print("[mac] migrazione a .app bundle: esco, l'agent riparte da dentro il bundle", flush=True)
        time.sleep(0.2)
        os._exit(0)
    except Exception as e:
        try:
            print(f"[mac] migrazione bundle fallita ({e}) — continuo (sync attiva)", flush=True)
        except Exception:
            pass


def _migrate_to_installed_service():
    """Windows/Linux: se il processo --service gira da un percorso DIVERSO da INSTALLED_BIN (tipico
    di chi riapre il binario scaricato dalla cartella Download invece dell'eseguibile gestito), MIGRA
    all'eseguibile stabile: copia il binario, ri-registra l'autostart, avvia INSTALLED_BIN --service
    ed esce. Cosi' il self-update (che parte SOLO da INSTALLED_BIN) scatta sempre ai giri successivi.
    No-op se gia' in INSTALLED_BIN. Best-effort: qualsiasi errore lascia il servizio a girare da qui
    (la sync resta attiva). Su macOS la migrazione la fa _mac_migrate_to_bundle()."""
    if not FROZEN:
        return
    sysname = platform.system()
    if sysname == "Darwin":
        return
    try:
        cur = os.path.abspath(sys.executable)
    except Exception:
        return
    if cur == os.path.abspath(INSTALLED_BIN):
        return  # gia' nell'eseguibile gestito: niente da fare
    try:
        if sysname == "Windows":
            install_windows()   # copia in INSTALLED_BIN + Run key + heal task + lancia INSTALLED_BIN --service
        else:
            install_linux()     # copia in INSTALLED_BIN + unit systemd + systemctl enable --now
        print("[migrate] passo all'eseguibile gestito (INSTALLED_BIN) — esco, riparte da li'", flush=True)
        time.sleep(0.3)
        os._exit(0)
    except Exception as e:
        try:
            print(f"[migrate] migrazione a INSTALLED_BIN fallita ({e}) — continuo da qui (sync attiva)", flush=True)
        except Exception:
            pass


def uninstall_macos():
    import subprocess
    import shutil
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LABEL}"], capture_output=True)
    subprocess.run(["launchctl", "unload", PLIST_PATH], capture_output=True)
    if os.path.exists(PLIST_PATH):
        os.remove(PLIST_PATH)
    # rimuove anche il .app bundle gestito + il vecchio binario nudo (installazioni pre-bundle)
    try:
        if os.path.isdir(MAC_APP_DIR):
            shutil.rmtree(MAC_APP_DIR, ignore_errors=True)
    except Exception:
        pass
    try:
        _legacy = os.path.join(DATA_DIR, "counselor-companion")
        if os.path.exists(_legacy):
            os.remove(_legacy)
    except Exception:
        pass


WIN_TASK_NAME = "CounselorCompanionHeal"   # scheduled task di self-heal (riavvio se morto)


def _win_install_heal_task():
    """Crea uno Scheduled Task per-utente che rilancia il Companion ogni 5 minuti: se e' gia' vivo
    il mutex singleton fa uscire subito la nuova istanza (no-op); se e' MORTO (crash/kill/hang
    irrecuperabile) lo rianima entro 5 minuti SENZA che il giocatore faccia nulla. Difensivo:
    qualunque errore non blocca l'install (resta la chiave Run come avvio al login)."""
    import subprocess
    try:
        cmd = subprocess.list2cmdline(_heal_argv())   # WATCHDOG legato a WoW: parte solo se WoW e' attivo
        # /SC MINUTE /MO 1: ogni minuto. Se WoW e' chiuso --heal esce subito; se e' aperto e il
        # Companion non gira, lo riavvia. Il mutex singleton evita doppioni. /F: sovrascrive.
        subprocess.run(["schtasks", "/Create", "/TN", WIN_TASK_NAME, "/TR", cmd,
                        "/SC", "MINUTE", "/MO", "1", "/F"],
                       capture_output=True, creationflags=0x08000000)  # CREATE_NO_WINDOW
    except Exception as e:
        print(f"[install] scheduled-task self-heal non creato ({e}) — resta l'avvio al login", flush=True)


def install_windows():
    import subprocess
    import winreg
    _ensure_installed_binary()
    cmd = subprocess.list2cmdline(_heal_argv())   # avvio al login = watchdog legato a WoW (gated)
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE)
        winreg.SetValueEx(key, WIN_RUN_VALUE, 0, winreg.REG_SZ, cmd)
        winreg.CloseKey(key)
    except Exception as e:
        # WinError 5: policy/antivirus blocca la chiave Run -> fallback: file .cmd nella cartella
        # Startup per-utente (scrittura file, quasi mai bloccata). Stesso watchdog legato a WoW.
        print(f"[install] Run-key bloccata ({e}) — fallback Startup folder", flush=True)
        try:
            import os as _os
            sd = _os.path.join(_os.environ.get("APPDATA", ""), "Microsoft", "Windows",
                               "Start Menu", "Programs", "Startup")
            _os.makedirs(sd, exist_ok=True)
            with open(_os.path.join(sd, "CounselorCompanion.cmd"), "w") as f:
                f.write("@echo off\r\nstart \"\" /min " + cmd + "\r\n")
        except Exception as e2:
            print(f"[install] anche Startup fallita ({e2}) — l'avvio automatico non sara' attivo", flush=True)
    _win_install_heal_task()   # watchdog ogni minuto: riavvia SOLO se WoW e' attivo
    DETACHED_PROCESS = 0x00000008
    CREATE_NO_WINDOW = 0x08000000
    # avvio IMMEDIATO post-install come --service (feedback subito: la tray compare anche a WoW chiuso,
    # e resta finche' non apri+chiudi WoW; da li' in poi la gestione e' del watchdog).
    subprocess.Popen(_service_argv(), creationflags=DETACHED_PROCESS | CREATE_NO_WINDOW,
                     close_fds=True)


def uninstall_windows():
    import subprocess
    import winreg
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE)
        winreg.DeleteValue(key, WIN_RUN_VALUE)
        winreg.CloseKey(key)
    except FileNotFoundError:
        pass
    try:
        subprocess.run(["schtasks", "/Delete", "/TN", WIN_TASK_NAME, "/F"],
                       capture_output=True, creationflags=0x08000000)
    except Exception:
        pass


def install_linux():
    import subprocess
    _ensure_installed_binary()
    os.makedirs(os.path.dirname(SYSTEMD_UNIT), exist_ok=True)
    execstart = " ".join(f'"{a}"' for a in _heal_argv())   # WATCHDOG legato a WoW
    # service NON-restart: --heal esce subito se WoW e' chiuso; il TIMER lo riprova ogni minuto.
    unit = (
        "[Unit]\nDescription=Counselor Companion (watchdog legato a WoW)\n\n"
        f"[Service]\nType=simple\nExecStart={execstart}\nRestart=no\n"
    )
    with open(SYSTEMD_UNIT, "w", encoding="utf-8") as f:
        f.write(unit)
    timer_path = SYSTEMD_UNIT.replace(".service", ".timer")
    timer = (
        "[Unit]\nDescription=Watchdog Counselor Companion (ricontrolla WoW ogni minuto)\n\n"
        "[Timer]\nOnBootSec=20\nOnUnitInactiveSec=60\nOnActiveSec=10\nUnit=counselor-companion.service\n\n"
        "[Install]\nWantedBy=default.target\n"
    )
    with open(timer_path, "w", encoding="utf-8") as f:
        f.write(timer)
    subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", "counselor-companion.timer"],
                   capture_output=True)


def uninstall_linux():
    import subprocess
    subprocess.run(["systemctl", "--user", "disable", "--now", "counselor-companion.timer"],
                   capture_output=True)
    subprocess.run(["systemctl", "--user", "disable", "--now", "counselor-companion.service"],
                   capture_output=True)
    for pth in (SYSTEMD_UNIT, SYSTEMD_UNIT.replace(".service", ".timer")):
        if os.path.exists(pth):
            os.remove(pth)


_WOW_FLAVORS = ["_forever_", "_classic_era_", "_classic_", "_retail_", "_ptr_"]


def wow_flavor_dirs():
    """Trova le cartelle 'flavor' di WoW (es. .../World of Warcraft/_forever_) su Mac/Windows/Linux."""
    home = os.path.expanduser("~")
    sysname = platform.system()
    if sysname == "Darwin":
        roots = ["/Applications/World of Warcraft", home + "/Applications/World of Warcraft"]
    elif sysname == "Windows":
        roots = _win_wow_roots()
    else:
        roots = [home + "/.wine/drive_c/Program Files (x86)/World of Warcraft"]
    roots = _cfg_wow_root() + _battlenet_roots() + roots   # scelta a mano / Battle.net hanno priorita'
    if sysname == "Linux":
        roots += _linux_wow_roots(home)
    found = []
    for r in roots:
        try:
            if not os.path.isdir(r):
                continue
            for fl in _WOW_FLAVORS:
                d = os.path.join(r, fl)
                if os.path.isdir(d):
                    found.append(d)
        except Exception:
            pass
    if not found:
        # Fallback: WoW in un percorso non standard -> scansione disco (una volta) e riprova.
        _disk_scan_cached()
        for r in _cfg_wow_root():
            try:
                for fl in _WOW_FLAVORS:
                    d = os.path.join(r, fl)
                    if os.path.isdir(d):
                        found.append(d)
            except Exception:
                pass
    return found


_DISK_SCAN_DONE = False


def _scan_disk_for_wow(max_seconds=25):
    """WoW non trovato nei percorsi noti -> scansione LIMITATA del disco per una cartella che
    contenga <flavor>/Interface (qualsiasi nome/percorso). Ritorna la WoW-root o None. Bounded
    (deadline + prune + profondita' max) per non rallentare; mai solleva."""
    import time as _t
    deadline = _t.time() + max_seconds
    sysname = platform.system()
    roots = []
    try:
        if sysname == "Windows":
            import string
            for dl in string.ascii_uppercase:
                p = dl + ":\\"
                if os.path.isdir(p):
                    roots.append(p)
        elif sysname == "Darwin":
            roots = ["/Applications", os.path.expanduser("~/Applications"),
                     os.path.expanduser("~"), "/Volumes"]
        else:
            _h = os.path.expanduser("~")
            roots = [_h, _h + "/.wine/drive_c"] + _linux_steamapps_dirs(_h)
    except Exception:
        return None
    SKIP = {"windows", "$recycle.bin", "system volume information", "appdata", "programdata",
            "node_modules", ".git", "perflogs", "recovery", "msocache", "config.msi",
            "library", "system", "private", ".trash", "proc", "sys", "dev", "tmp"}

    def is_wow_root(d):
        try:
            for fl in _WOW_FLAVORS:
                if os.path.isdir(os.path.join(d, fl, "Interface")):
                    return True
        except Exception:
            pass
        return False

    MAXDEPTH = 5
    for root in roots:
        stack = [(root, 0)]
        while stack:
            if _t.time() > deadline:
                return None
            cur, depth = stack.pop()
            subdirs = []
            try:
                with os.scandir(cur) as it:
                    for e in it:
                        try:
                            if not e.is_dir(follow_symlinks=False):
                                continue
                        except Exception:
                            continue
                        nm = e.name
                        if nm.startswith(".") or nm.lower() in SKIP:
                            continue
                        full = e.path
                        if is_wow_root(full):
                            return full
                        if depth < MAXDEPTH:
                            subdirs.append((full, depth + 1))
            except Exception:
                continue
            # esplora PRIMA le cartelle "promettenti" (giochi/blizzard) -> trova prima
            subdirs.sort(key=lambda t: 0 if any(k in os.path.basename(t[0]).lower()
                         for k in ("warcraft", "wow", "blizzard", "game", "battle")) else 1)
            stack.extend(reversed(subdirs))
    return None


def _disk_scan_cached():
    """Esegue la scansione disco UNA volta (se WoW non e' gia' noto) e persiste cfg['wow_root']."""
    global _DISK_SCAN_DONE
    try:
        cfg = load_json(CFG_PATH, {})
        if cfg.get("wow_root") and os.path.isdir(cfg["wow_root"]):
            return
        if _DISK_SCAN_DONE:
            return
        _DISK_SCAN_DONE = True
        print("[detect] WoW non nei percorsi noti: scansione del disco (una volta)…", flush=True)
        hit = _scan_disk_for_wow()
        if hit:
            cfg["wow_root"] = hit
            save_json(CFG_PATH, cfg)
            print(f"[detect] WoW trovato su disco: {hit}", flush=True)
        else:
            print("[detect] scansione disco: WoW non trovato.", flush=True)
    except Exception:
        pass


# ---------- combat log → perf encounters ----------
# Su WoW Forever l'addon NON puo' leggere il combat log in gioco (valori "secret"
# → ADDON_ACTION_BLOCKED). Qui, lato companion, parsiamo il file testuale che WoW
# scrive su disco quando l'utente attiva /combatlog, e ne ricaviamo gli encounter
# (dmg/heal/durata) del PROPRIO personaggio da inviare come body["perf"].

# Riga tipo: "11/7/2026 16:38:02.6111  SPELL_DAMAGE,srcGUID,\"srcName\",srcFlags,..."
CL_TS_RE = re.compile(r"^(\d+/\d+/\d+)\s+([\d:.]+)\s+(.*)$")
# Il primo campo dei "advanced params" e' un GUID (o 16 zeri per nil); serve a capire
# se la riga include il blocco advanced (su Forever e' presente: 19 campi).
CL_GUID_RE = re.compile(r"^(?:Player|Creature|Pet|Vehicle|GameObject|BattlePet|BNetAccount|Vignette|Cast|Item)-")
CL_ADV_FIELDS = 19          # n. campi del blocco advanced osservato su Forever
CL_GAP_S = 5.0              # inattivita' del proprio char che chiude un encounter
CL_MIN_DUR_S = 5.0          # encounter piu' corti si scartano
CL_DAMAGE_EVENTS = {
    "SWING_DAMAGE", "SPELL_DAMAGE", "SPELL_PERIODIC_DAMAGE", "RANGE_DAMAGE",
    "SPELL_BUILDING_DAMAGE", "DAMAGE_SHIELD", "DAMAGE_SPLIT",
}
# NB: SWING_DAMAGE_LANDED e' volutamente escluso: duplica SWING_DAMAGE (stesso ts/amount).
CL_HEAL_EVENTS = {"SPELL_HEAL", "SPELL_PERIODIC_HEAL", "SPELL_BUILDING_HEAL"}


def _cl_split_csv(s: str):
    """Split CSV del combat log rispettando le virgolette (i nomi possono contenere virgole)."""
    out, cur, q = [], [], False
    for ch in s:
        if ch == '"':
            q = not q
            cur.append(ch)
        elif ch == "," and not q:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return out


def _cl_parse_ts(dpart: str, tpart: str):
    """'11/7/2026' + '16:38:02.6111' → epoch locale (float). None se non parsabile."""
    try:
        mo, da, yr = dpart.split("/")
        hh, mm, rest = tpart.split(":")
        ss, _, frac = rest.partition(".")
        base = time.mktime((int(yr), int(mo), int(da), int(hh), int(mm), int(ss), 0, 0, -1))
        return base + (float("0." + frac) if frac else 0.0)
    except Exception:
        return None


def newest_combatlog():
    """Il file WoWCombatLog-*.txt piu' recente (per mtime) tra le installazioni WoW trovate."""
    cands = []
    for fl in wow_flavor_dirs():
        cands += glob.glob(os.path.join(fl, "Logs", "WoWCombatLog-*.txt"))
    if not cands:
        return None
    try:
        return max(cands, key=lambda p: os.path.getmtime(p))
    except Exception:
        return None


# --- RAID METER: bitmask dei sourceFlags del combat log (COMBATLOG_OBJECT_*) ---
# Per attribuire il danno/cura ai SOLI GIOCATORI del raid (non mob/NPC/pet) usiamo:
#   • tipo oggetto GIOCATORE: 0x00000400 (COMBATLOG_OBJECT_TYPE_PLAYER)
#   • affiliazione raid/party/mine: 0x1(MINE)|0x2(PARTY)|0x4(RAID) = 0x7
# Un source e' un giocatore del raid se (flags & PLAYER) e (flags & AFFIL_RAID).
CL_OBJ_TYPE_PLAYER = 0x00000400
CL_AFFIL_RAID = 0x7           # MINE | PARTY | RAID
CL_DUR_FLOOR_S = 1.0          # floor della durata attiva (evita dps assurdi su 1 solo evento)

# --- parsing del blocco Lua CounselorDB.perf_sessions dalle SavedVariables ---
# L'addon (altro componente) scrive una SavedVariable:
#   CounselorDB.perf_sessions = { {["id"]="...",["start"]=<epoch>,["stop"]=<epoch|nil>,["by"]="..."}, ... }
# stop assente/nil ⇒ sessione ancora APERTA (conta fino ad ora). Non e' JSON: lo
# leggiamo direttamente dal testo Lua del file (lo stesso gia' letto per il payload).
_RE_SESS_ID = re.compile(r'\["id"\]\s*=\s*"((?:[^"\\]|\\.)*)"')
_RE_SESS_ID_NUM = re.compile(r'\["id"\]\s*=\s*(-?\d+)')
_RE_SESS_BY = re.compile(r'\["by"\]\s*=\s*"((?:[^"\\]|\\.)*)"')
_RE_SESS_START = re.compile(r'\["start"\]\s*=\s*(-?\d+)')
_RE_SESS_STOP = re.compile(r'\["stop"\]\s*=\s*(-?\d+)')


def _lua_balanced_block(text: str, open_idx: int):
    """Ritorna la sottostringa dal '{' in open_idx fino alla '}' che lo bilancia,
    rispettando le stringhe Lua (le graffe dentro le virgolette non contano)."""
    depth, i, n, instr = 0, open_idx, len(text), False
    while i < n:
        ch = text[i]
        if instr:
            if ch == "\\":
                i += 2; continue
            if ch == '"':
                instr = False
        else:
            if ch == '"':
                instr = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[open_idx:i + 1]
        i += 1
    return None


def _parse_lua_session(sub: str):
    """Da un sotto-blocco Lua {...} estrae {id,start,stop,by}. None se id o start mancano."""
    out = {}
    m = _RE_SESS_ID.search(sub)
    if m:
        out["id"] = _unescape_lua(m.group(1))
    else:
        m = _RE_SESS_ID_NUM.search(sub)
        if m:
            out["id"] = m.group(1)
    m = _RE_SESS_START.search(sub)
    if not m:
        return None
    try:
        out["start"] = int(m.group(1))
    except Exception:
        return None
    m = _RE_SESS_STOP.search(sub)
    out["stop"] = int(m.group(1)) if m else None      # assente ⇒ sessione aperta
    m = _RE_SESS_BY.search(sub)
    if m:
        out["by"] = _unescape_lua(m.group(1))
    if not out.get("id"):
        return None
    return out


def extract_perf_sessions(text: str):
    """Estrae CounselorDB.perf_sessions dal testo SavedVariables → lista di dict
    {id,start,stop,by}. Lista vuota se la SavedVariable non c'e'/non e' parsabile."""
    idx = text.find('["perf_sessions"]')
    if idx < 0:
        idx = text.find("perf_sessions")
    if idx < 0:
        return []
    eq = text.find("=", idx)
    if eq < 0:
        return []
    ob = text.find("{", eq)
    if ob < 0:
        return []
    block = _lua_balanced_block(text, ob)
    if not block:
        return []
    inner = block[1:-1]
    sessions, i, n = [], 0, len(inner)
    while i < n:
        if inner[i] == "{":
            sub = _lua_balanced_block(inner, i)
            if not sub:
                break
            s = _parse_lua_session(sub)
            if s:
                sessions.append(s)
            i += len(sub)
        else:
            i += 1
    return sessions


def _session_windows(sessions):
    """Normalizza le sessioni in finestre (sid, start, end, by, is_open). Per le sessioni
    aperte (stop=None) end = ora. Scarta le incoerenti (end < start, id/start mancanti)."""
    now = time.time()
    out = []
    for s in sessions or []:
        sid = str(s.get("id") or "")
        start = s.get("start")
        if not sid or not isinstance(start, int):
            continue
        stop = s.get("stop")
        is_open = stop is None
        end = now if is_open else stop
        try:
            end = float(end)
        except Exception:
            continue
        if end < start:
            continue
        out.append((sid, float(start), end, s.get("by"), is_open))
    return out


def parse_combat_perf(char_name, char_level, state: dict, sessions):
    """RAID METER basato su sessioni. Legge le righe NUOVE del combat log del CAPO RAID
    (il suo file contiene gli eventi di TUTTI i presenti, come WarcraftLogs) e aggrega
    danno/cura PER GIOCATORE e PER SESSIONE. Ritorna una lista di record perf:
       {char, dmg, heal, dps, hps, dur, ts, zone, level, session}

    - Considera SOLO gli eventi che cadono dentro una sessione [start, stop or now].
      Eventi fuori da ogni sessione (mob/trash casuali) ⇒ IGNORATI (niente DPS spuri).
    - Sorgente contato SOLO se e' un GIOCATORE del raid: (sflags & PLAYER 0x400) e
      (sflags & 0x7 MINE|PARTY|RAID). Esclude NPC/mob e i pet (tipo PET, non PLAYER).
    - Giocatore identificato dal sourceName, normalizzato con strip del realm sul 1o '-'
      ('Luchidra-Ii-Normal-EU' → 'Luchidra'). level ignoto per gli altri ⇒ None (solo il
      proprio char ha level, se noto).
    - Heal effettivo = amount - overhealing. dps = dmg/dur, hps = heal/dur.
    - dur = durata ATTIVA del giocatore nella sessione (ultimo - primo suo evento), con
      floor CL_DUR_FLOOR_S. ts del record = inizio della sessione (raggruppa i giocatori).
    - Posizione letta tracciata in state['combatlog'] (byte offset) e aggregati parziali
      in state['perf_agg'] (persistenti): le sessioni APERTE accumulano tra un poll e
      l'altro e vengono re-inviate con i totali aggiornati (il backend fa UPSERT).
    - Se non ci sono sessioni ⇒ non invia nulla. Robusto a file assente/righe malformate.
    """
    windows = _session_windows(sessions)
    if not windows:
        return []                        # nessuna sessione di raid → non inviare nulla
    path = newest_combatlog()
    if not path:
        return []
    cl = state.setdefault("combatlog", {})
    agg = state.setdefault("perf_agg", {})   # key "sid|player_lc" → accumulatore persistente
    reset = False
    if cl.get("path") != path:          # nuovo file di log → riparti da capo
        cl["path"] = path
        cl["offset"] = 0
        reset = True
    try:
        size = os.path.getsize(path)
    except Exception:
        return []
    start = cl.get("offset", 0)
    if not isinstance(start, int) or start < 0 or start > size:
        start = 0                        # offset incoerente / file troncato o sostituito
        reset = True
    if reset:
        agg.clear()                      # re-lettura da 0 ⇒ azzera per non ri-contare

    current_zone = cl.get("zone")        # continua la zona vista nel file
    last_complete = start
    touched = set()                      # sessioni con nuovi eventi in questo poll
    name_lc = (char_name or "").lower()
    try:
        lvl_self = int(char_level) if char_level is not None else None
    except Exception:
        lvl_self = None

    try:
        f = open(path, "rb")
    except Exception as e:
        print(f"[perf] non apro {path}: {e}")
        return []
    try:
        f.seek(start)
        while True:
            raw = f.readline()
            if not raw:
                break
            if not raw.endswith(b"\n"):
                # riga parziale in coda (file in scrittura): non consumarla
                break
            last_complete = f.tell()
            try:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                m = CL_TS_RE.match(line)
                if not m:
                    continue
                dpart, tpart, csv = m.groups()
                sub = csv.split(",", 1)[0]
                if sub == "ZONE_CHANGE":
                    fs = _cl_split_csv(csv)
                    if len(fs) >= 3:
                        current_zone = fs[2].strip('"') or None
                    continue
                is_dmg = sub in CL_DAMAGE_EVENTS
                is_heal = sub in CL_HEAL_EVENTS
                if not (is_dmg or is_heal):
                    continue
                fs = _cl_split_csv(csv)
                if len(fs) < 9:
                    continue
                # SOLO giocatori del raid: tipo PLAYER e affiliazione MINE|PARTY|RAID.
                try:
                    sflags = int(fs[3], 16) if fs[3].lower().startswith("0x") else int(fs[3])
                except Exception:
                    sflags = 0
                if not ((sflags & CL_OBJ_TYPE_PLAYER) and (sflags & CL_AFFIL_RAID)):
                    continue
                ts = _cl_parse_ts(dpart, tpart)
                if ts is None:
                    continue
                sid = None
                for w in windows:
                    if w[1] <= ts <= w[2]:
                        sid = w[0]; break
                if sid is None:
                    continue             # evento fuori da ogni sessione → ignora
                # posizione dell'amount: dopo i campi base (+prefix spell) e il blocco advanced.
                p = 9 if sub.startswith("SWING") else 12
                if p >= len(fs):
                    continue
                tok = fs[p]
                adv = bool(CL_GUID_RE.match(tok)) or tok == "0" * 16
                amt_idx = p + (CL_ADV_FIELDS if adv else 0)
                if amt_idx >= len(fs):
                    continue
                try:
                    amount = int(fs[amt_idx])
                except Exception:
                    continue
                if is_heal:
                    try:
                        over = int(fs[amt_idx + 2]) if amt_idx + 2 < len(fs) else 0
                    except Exception:
                        over = 0
                    dv, hv = 0, max(0, amount - over)   # heal effettivo = amount - overhealing
                else:
                    dv, hv = (amount if amount > 0 else 0), 0
                player = fs[2].strip('"').split("-", 1)[0]
                if not player:
                    continue
                key = sid + "|" + player.lower()
                a = agg.get(key)
                if a is None:
                    a = {"sid": sid, "player": player, "first": ts, "last": ts,
                         "dmg": 0, "heal": 0, "zone": current_zone}
                    agg[key] = a
                if ts < a["first"]:
                    a["first"] = ts
                if ts > a["last"]:
                    a["last"] = ts
                a["dmg"] += dv
                a["heal"] += hv
                if not a.get("zone"):
                    a["zone"] = current_zone
                touched.add(sid)
            except Exception:
                continue  # riga malformata: ignorala, non interrompere il parsing
    finally:
        f.close()

    cl["offset"] = last_complete
    cl["zone"] = current_zone

    # bound memoria: scarta gli accumulatori di sessioni non piu' presenti nella SavedVariable
    live = {w[0] for w in windows}
    sid_start = {w[0]: w[1] for w in windows}
    for k in list(agg.keys()):
        if agg[k].get("sid") not in live:
            del agg[k]

    emit = []
    for a in agg.values():
        if a["sid"] not in touched:
            continue                     # nessun nuovo evento questo giro → non re-inviare
        if (a["dmg"] + a["heal"]) <= 0:
            continue
        dur = max(a["last"] - a["first"], CL_DUR_FLOOR_S)
        dmg, heal = int(a["dmg"]), int(a["heal"])
        player_lc = a["player"].lower()
        emit.append({
            "char": a["player"],
            "ts": int(sid_start.get(a["sid"], a["first"])),
            "dur": round(dur, 1),
            "dmg": dmg,
            "heal": heal,
            "dps": round(dmg / dur, 1),
            "hps": round(heal / dur, 1),
            "level": lvl_self if (name_lc and player_lc == name_lc) else None,
            "zone": a.get("zone"),
            "session": a["sid"],
        })
    return emit


def install_addon():
    """Installa/aggiorna l'addon Counselor dentro Interface/AddOns di ogni WoW trovato,
    scaricando lo zip dal sito (breadcrumb di stato). Trasparente per l'utente."""
    print("[addon] Cerco l'installazione di World of Warcraft…", flush=True)
    dirs = wow_flavor_dirs()
    if not dirs:
        print("[addon] WoW non trovato ora — l'addon verra' installato appena WoW sara' presente.", flush=True)
        return 0
    import io
    import zipfile
    print(f"[addon] Scarico l'addon da {SERVER}…", flush=True)
    try:
        ctx = SSL_CTX or build_ssl_context()
        req = urllib.request.Request(SERVER + "/download/counselor-addon.zip",
                                     headers={"User-Agent": "CounselorCompanion"})
        with urllib.request.urlopen(req, timeout=30, context=ctx) as r:
            data = r.read()
    except Exception as e:
        print(f"[addon] download fallito: {e}", flush=True)
        return 0
    ok = 0
    for fl in dirs:
        addons = os.path.join(fl, "Interface", "AddOns")
        try:
            os.makedirs(addons, exist_ok=True)
            # CLEAN INSTALL: elimina la cartella Counselor esistente PRIMA di estrarre, così non
            # sopravvive nessun file orfano di versioni vecchie (es. .lua rinominati non piu' nello
            # zip). extractall da solo sovrascrive i file omonimi ma lascia gli orfani. Difensivo:
            # non tocca SavedVariables (stanno in WTF, non in AddOns) ne' altri addon.
            try:
                import shutil
                _dst = os.path.join(addons, "Counselor")
                if os.path.isdir(_dst):
                    shutil.rmtree(_dst, ignore_errors=True)
            except Exception:
                pass
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                z.extractall(addons)  # contiene la cartella Counselor/
            print(f"[addon] ✓ installato (clean) in {addons}", flush=True)
            ok += 1
        except Exception as e:
            print(f"[addon] errore in {addons}: {e}", flush=True)
    return ok


def stop_previous():
    """Disinstalla/ferma un'eventuale versione precedente del companion PRIMA di reinstallare:
    senza questo, su Windows il binario installato risulta 'occupato' (file in uso) e il lock
    singleton del vecchio processo blocca il nuovo ('gia' in esecuzione'). Non solleva mai."""
    import subprocess
    import time as _t
    sysname = platform.system()
    try:
        if sysname == "Darwin":
            uid = os.getuid()
            subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LABEL}"], capture_output=True)
            subprocess.run(["launchctl", "unload", PLIST_PATH], capture_output=True)
            subprocess.run(["pkill", "-f", INSTALLED_BIN], capture_output=True)
        elif sysname == "Windows":
            # killa SOLO le altre istanze (non il processo corrente, che gira dalla cartella Download).
            # creationflags CREATE_NO_WINDOW: taskkill e' una console-app -> senza, lampeggia un prompt nero.
            subprocess.run(["taskkill", "/F", "/IM", "counselor-companion.exe",
                            "/FI", f"PID ne {os.getpid()}"], capture_output=True,
                           creationflags=0x08000000)
        else:
            subprocess.run(["systemctl", "--user", "stop", LABEL], capture_output=True)
            subprocess.run(["pkill", "-f", INSTALLED_BIN], capture_output=True)
    except Exception:
        pass
    # libera il lock singleton del vecchio processo
    try:
        if os.path.exists(LOCK_PATH):
            os.remove(LOCK_PATH)
    except Exception:
        pass
    # Windows: attende che l'handle sull'exe installato sia rilasciato (max ~3s), cosi' la copia non fallisce
    if sysname == "Windows" and FROZEN and os.path.exists(INSTALLED_BIN):
        for _ in range(10):
            try:
                with open(INSTALLED_BIN, "ab"):
                    pass
                break
            except Exception:
                _t.sleep(0.3)


def _purge_old_install():
    """Pulizia COMPLETA di una versione precedente PRIMA di reinstallare: rimuove autostart + registro
    (Windows Run key + scheduled task), LaunchAgent (Mac), unit systemd (Linux) e i file temporanei
    di self-update. Cosi' non restano residui o registrazioni vecchie che litigano. Non solleva mai."""
    sysname = platform.system()
    try:
        if sysname == "Windows":
            uninstall_windows()     # elimina valore di registro Run + scheduled task
        elif sysname == "Darwin":
            uninstall_macos()       # bootout + rimuove il LaunchAgent plist
        else:
            uninstall_linux()       # disable + rimuove la unit systemd
    except Exception:
        pass
    # rimuovi i residui di aggiornamento nella cartella d'installazione
    try:
        installdir = os.path.dirname(os.path.abspath(INSTALLED_BIN))
        for junk in ("counselor-companion.new.exe", ".counselor-update.tmp", "addon_update.zip"):
            p = os.path.join(installdir, junk)
            if os.path.exists(p):
                os.remove(p)
    except Exception:
        pass


def do_install():
    sysname = platform.system()
    # 0) ferma/disinstalla la versione precedente (evita 'occupato' / lock gia' preso)
    stop_previous()
    # 0b) PULIZIA TOTALE dei residui della versione precedente (autostart + registro + temp)
    _purge_old_install()
    # 1) installa l'addon dentro WoW (trasparente)
    try:
        addon_ok = install_addon()
    except Exception:
        addon_ok = 0
    # 2) installa il companion come servizio di background
    try:
        if sysname == "Darwin":
            install_macos()
        elif sysname == "Windows":
            install_windows()
        else:
            install_linux()
    except Exception as e:
        _msgbox("Counselor — errore", f"Installazione fallita: {e}")
        raise
    addon_line = (f"Addon installato in WoW ({addon_ok} cartelle). " if addon_ok
                  else "Addon: WoW non trovato ora, lo installero' appena presente. ")
    _msgbox("Counselor",
            "Installato. Counselor gira in background e si avvia da solo a ogni login.\n\n"
            + addon_line + "\n\n"
            "Unica cosa che devi fare: registrarti su https://counselor.jeevesaicloud.com,\n"
            "generare il pairing-code e incollarlo nell'addon in gioco (/co). Poi basta.")
    # Notifica leggera di conferma installazione (una sola volta, gate via state).
    try:
        st = load_json(STATE_PATH, {})
        if not st.get("notified_install"):
            notify("Counselor", "Counselor installato — entra in gioco e fai /reload")
            st["notified_install"] = True
            save_json(STATE_PATH, st)
    except Exception:
        pass


def do_uninstall():
    sysname = platform.system()
    if sysname == "Darwin":
        uninstall_macos()
    elif sysname == "Windows":
        uninstall_windows()
    else:
        uninstall_linux()
    _msgbox("Counselor", "Disinstallato: il servizio in background non si avviera' piu'.")


def print_status():
    sysname = platform.system()
    installed = os.path.exists(
        PLIST_PATH if sysname == "Darwin" else SYSTEMD_UNIT) if sysname != "Windows" else None
    if sysname == "Windows":
        try:
            import winreg
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                 r"Software\Microsoft\Windows\CurrentVersion\Run")
            winreg.QueryValueEx(key, WIN_RUN_VALUE)
            installed = True
        except Exception:
            installed = False
    print(f"Counselor Companion — stato")
    print(f"  autostart installato: {'si' if installed else 'no'}")
    print(f"  binario:              {INSTALLED_BIN if FROZEN else os.path.abspath(__file__)}")
    print(f"  dati/log:             {DATA_DIR}")
    print(f"  server:               {SERVER}")


# ---------- auto-update dell'addon ----------
def _read_toc_version(toc_path: str):
    """Legge la riga '## Version:' da un .toc. None se assente/illeggibile."""
    try:
        with open(toc_path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                s = line.strip()
                if s.lower().startswith("## version:"):
                    return s.split(":", 1)[1].strip() or None
    except Exception:
        pass
    return None


def _wow_roots_all(cfg=None):
    """Tutte le root candidate di WoW (senza filtri): quelle di autodetect_paths."""
    home = os.path.expanduser("~")
    sysname = platform.system()
    if sysname == "Darwin":
        roots = ["/Applications/World of Warcraft",
                 home + "/Applications/World of Warcraft"]
    elif sysname == "Windows":
        roots = _win_wow_roots()
    else:
        roots = _linux_wow_roots(home)
    if cfg and cfg.get("wow_root"):
        roots = [cfg["wow_root"]] + roots
    roots += _cfg_wow_root()
    roots += _battlenet_roots()
    return roots


def _addons_dirs_detect(cfg=None) -> list:
    """Cartelle Interface/AddOns di OGNI flavor WoW trovato (root/*/Interface), anche SENZA
    SavedVariables: e' il caso del primo install su una macchina pulita (mai avuto l'addon)."""
    out = []
    for base in _wow_roots_all(cfg):
        try:
            for flavor in glob.glob(os.path.join(base, "*", "Interface")):
                if os.path.isdir(flavor):
                    ad = os.path.join(flavor, "AddOns")
                    if ad not in out:
                        out.append(ad)
        except Exception:
            pass
    return out


def _addons_dir_from_sv(sv_path: str):
    """Da .../<flavor>/WTF/Account/.../SavedVariables/Counselor.lua risale alla radice
    del flavor (la cartella che contiene sia WTF sia Interface) e ritorna
    <flavor>/Interface/AddOns. None se non ricostruibile."""
    try:
        d = os.path.dirname(os.path.abspath(sv_path))
        for _ in range(10):
            parent = os.path.dirname(d)
            if not parent or parent == d:
                break
            d = parent
            if os.path.isdir(os.path.join(d, "WTF")) and os.path.isdir(os.path.join(d, "Interface")):
                return os.path.join(d, "Interface", "AddOns")
    except Exception:
        pass
    return None


def _zip_names_safe(names) -> bool:
    """True se OGNI nome nello zip resta dentro Counselor/ (anti path-traversal):
    deve iniziare con 'Counselor/', senza '..', senza path assoluti (POSIX o drive Windows)."""
    for n in names:
        nn = (n or "").replace("\\", "/")
        if not nn.startswith("Counselor/"):
            return False
        if nn.startswith("/") or (len(nn) > 1 and nn[1] == ":"):
            return False
        if ".." in nn.split("/"):
            return False
    return True


def addon_autoupdate(paths, state) -> None:
    """Mantiene l'addon Counselor sempre all'ultima versione, senza dipendere da CurseForge.
    Ricava le cartelle Interface/AddOns dai path SavedVariables watchati, confronta la versione
    installata con quella del server (GET /v1/addon/version) e, se diversa, scarica+estrae lo zip
    (verificato e anti path-traversal). Throttle via state['addon_update_ts']. Non solleva MAI."""
    try:
        # 1) cartelle AddOns uniche ricavate dai path watchati
        targets = []
        for p in paths or []:
            ad = _addons_dir_from_sv(p)
            if ad and ad not in targets:
                targets.append(ad)
        if not targets:
            # mai avuto l'addon → nessun SavedVariables: cerca Interface/AddOns direttamente,
            # senza questo giro il primo install non partirebbe MAI.
            targets = _addons_dirs_detect(load_json(CFG_PATH) or {})
        if not targets:
            return  # WoW non ancora individuabile: niente da fare, non consumiamo il throttle

        # 2) throttle: non piu' di una volta ogni ~30 min
        now = time.time()
        try:
            last = float(state.get("addon_update_ts") or 0)
        except Exception:
            last = 0.0
        if now - last < ADDON_UPDATE_THROTTLE_S:
            return
        state["addon_update_ts"] = now
        save_json(STATE_PATH, state)

        import io
        import zipfile

        # 3) versione remota
        ctx = SSL_CTX or build_ssl_context()
        req = urllib.request.Request(SERVER + "/v1/addon/version",
                                     headers={"User-Agent": "CounselorCompanion"})
        with urllib.request.urlopen(req, timeout=20, context=ctx) as r:
            info = json.loads(r.read().decode("utf-8", "ignore")) or {}
        remote_ver = info.get("version")
        url = info.get("url") or "/download/counselor-addon.zip"
        if not remote_ver:
            return  # server non espone una versione valida

        data = None  # zip scaricato on-demand (una sola volta)
        for addons in targets:
            try:
                addon_dir = os.path.join(addons, "Counselor")
                installed = (_read_toc_version(os.path.join(addon_dir, "Counselor.toc"))
                             if os.path.isdir(addon_dir) else None)
                if installed:
                    state["addon_ver"] = installed   # telemetria: versione addon installata (dashboard)
                    global _ADDON_VER_SEEN
                    _ADDON_VER_SEEN = installed       # anche su ingest (X-Addon-Version sempre presente)
                if installed == remote_ver:
                    print(f"[addon] gia' aggiornato ({remote_ver})", flush=True)
                    continue
                # 4) scarica lo zip (una volta per giro)
                if data is None:
                    dreq = urllib.request.Request(SERVER + url,
                                                  headers={"User-Agent": "CounselorCompanion"})
                    with urllib.request.urlopen(dreq, timeout=30, context=ctx) as r2:
                        data = r2.read()
                # file temporaneo + verifica zip valido
                tmp = os.path.join(DATA_DIR, "addon_update.zip")
                with open(tmp, "wb") as fh:
                    fh.write(data)
                try:
                    if not zipfile.is_zipfile(tmp):
                        print("[addon] zip non valido — salto l'update", flush=True)
                        return
                    with zipfile.ZipFile(tmp) as z:
                        if not _zip_names_safe(z.namelist()):
                            print("[addon] zip sospetto (path traversal) — salto l'update", flush=True)
                            return
                        os.makedirs(addons, exist_ok=True)
                        z.extractall(addons)  # solo dentro Interface/AddOns
                finally:
                    try:
                        os.remove(tmp)
                    except Exception:
                        pass
                print(f"[addon] aggiornato {installed} -> {remote_ver}", flush=True)
                # NIENTE popup OS a ogni update dell'addon: dava fastidio agli utenti (ancora di piu'
                # con rilasci frequenti, un avviso per ogni versione). L'update e' silenzioso, resta
                # solo nel log. Il promemoria "/reload" e' gia' il banner ambra nel pannello Counselor.
                if state.get("notified_addon_ver") != remote_ver:
                    state["notified_addon_ver"] = remote_ver
                    save_json(STATE_PATH, state)
            except Exception as e:
                print(f"[addon] update fallito in {addons}: {e}", flush=True)
    except Exception as e:
        try:
            print(f"[addon] autoupdate error: {e}", flush=True)
        except Exception:
            pass


# ---------- self-update del Companion ----------
def _current_os() -> str:
    s = platform.system()
    if s == "Windows":
        return "win"
    if s == "Darwin":
        return "mac"
    return "linux"


def _any_char_token(state):
    """Un qualsiasi char_token persistito (stesso usato per /v1/snapshot e /v1/ingest).
    None se il Companion non e' ancora stato collegato (nessun pairing-code incollato)."""
    for v in (state.get("char_tokens") or {}).values():
        if v:
            return v
    return None


def _all_char_tokens(state):
    """Tutti i char_token persistiti. In state possono restare token STALE di chiavi vecchie
    (es. 'nome@camwow eu4 realm 7 pve' rinominato poi 'nome@'): il primo non e' detto sia valido
    e il server risponde 401 — chi usa il token deve provare i successivi."""
    out = []
    for v in (state.get("char_tokens") or {}).values():
        if v and v not in out:
            out.append(v)
    return out


def _win_swap_restart(installdir: str, new_exe: str) -> None:
    """Windows: un .exe in esecuzione non puo' essere sovrascritto. Scriviamo .new.exe e
    lanciamo DETACHED un .cmd che attende la chiusura del processo, fa il move e riavvia."""
    import subprocess
    target = INSTALLED_BIN  # <installdir>\counselor-companion.exe
    tmpdir = os.environ.get("TEMP") or os.environ.get("TMP") or installdir
    cmd_path = os.path.join(tmpdir, "counselor-update.cmd")
    script = (
        "@echo off\r\n"
        "ping 127.0.0.1 -n 3 >nul\r\n"
        ":loop\r\n"
        'tasklist /FI "IMAGENAME eq counselor-companion.exe" 2>nul | find /I "counselor-companion.exe" >nul\r\n'
        "if not errorlevel 1 (\r\n"
        "  ping 127.0.0.1 -n 2 >nul\r\n"
        "  goto loop\r\n"
        ")\r\n"
        f'move /Y "{new_exe}" "{target}" >nul\r\n'
        f'start "" "{target}" --service\r\n'
        'del "%~f0"\r\n'
    )
    with open(cmd_path, "w", encoding="utf-8") as fh:
        fh.write(script)
    DETACHED_PROCESS = 0x00000008
    CREATE_NO_WINDOW = 0x08000000
    # ⚠ NIENTE finestra a video: con CREATE_NO_WINDOW il cmd NON ha console e i suoi figli console
    # (tasklist/find) ne ALLOCANO UNA NUOVA VISIBILE -> i gildani vedevano un prompt nero 'find ...'.
    # Soluzione robusta: lanciare il .cmd tramite un VBS con WScript.Shell.Run(..., 0) = finestra
    # NASCOSTA per il cmd E per tutti i suoi figli. La .vbs si auto-cancella.
    try:
        vbs_path = os.path.join(tmpdir, "counselor-update.vbs")
        vbs = ('Set sh = CreateObject("WScript.Shell")\r\n'
               'sh.Run "cmd /c ""' + cmd_path + '""", 0, False\r\n'
               'CreateObject("Scripting.FileSystemObject").DeleteFile WScript.ScriptFullName\r\n')
        with open(vbs_path, "w", encoding="utf-8") as fh:
            fh.write(vbs)
        subprocess.Popen(["wscript.exe", vbs_path],
                         creationflags=DETACHED_PROCESS | CREATE_NO_WINDOW, close_fds=True)
    except Exception:
        # fallback: avvio diretto (puo' lampeggiare una finestra, ma l'update avviene comunque)
        subprocess.Popen(["cmd", "/c", cmd_path],
                         creationflags=DETACHED_PROCESS | CREATE_NO_WINDOW, close_fds=True)
    print("[self-update] swap Windows avviato (nascosto) — esco per lasciare sostituire l'exe", flush=True)
    os._exit(0)


def _ver_tuple(v):
    """'1.1.5' -> (1,1,5) per confronto ordinato. Robusto a formati strani (ritorna (0,) in caso)."""
    try:
        return tuple(int(x) for x in str(v).strip().split(".") if x != "")
    except Exception:
        return (0,)


def self_update(state) -> None:
    """Auto-aggiornamento del Companion stesso. CRITICO: ogni ramo in try/except, qualsiasi
    fallimento lascia il Companion funzionante com'e' (nessun crash, nessun exit non voluto).

    - Solo binario frozen (PyInstaller). Procede SOLO se gia' in esecuzione dalla cartella
      stabile installata (== INSTALLED_BIN): al primo avvio (da Download) non fa nulla, sara'
      do_install a copiarlo e il self-update partira' dai giri successivi.
    - Throttle ~2h via state['companion_update_ts'].
    - GET /v1/companion/version: se == COMPANION_VERSION o manca lo sha per il proprio OS → salta.
    - Scarica /v1/companion/binary?os= con X-Char-Token, verifica sha256, poi swap atomico:
      mac/linux os.replace + os._exit(0) (LaunchAgent/systemd riavviano); Windows via .cmd.
    """
    try:
        if not FROZEN:
            return
        # Guard primo-avvio: solo se giriamo gia' dalla cartella installata stabile.
        try:
            cur_exe = os.path.abspath(sys.executable)
        except Exception:
            return
        if cur_exe != os.path.abspath(INSTALLED_BIN):
            return  # gira da Download/primo run → self-update rimandato ai giri successivi

        now = time.time()
        try:
            last = float(state.get("companion_update_ts") or 0)
        except Exception:
            last = 0.0
        if now - last < COMPANION_UPDATE_THROTTLE_S:
            return
        state["companion_update_ts"] = now
        save_json(STATE_PATH, state)

        osname = _current_os()
        ctx = SSL_CTX or build_ssl_context()
        req = urllib.request.Request(SERVER + "/v1/companion/version",
                                     headers={"User-Agent": "CounselorCompanion"})
        with urllib.request.urlopen(req, timeout=20, context=ctx) as r:
            info = json.loads(r.read().decode("utf-8", "ignore")) or {}
        remote_ver = info.get("version")
        # Aggiorna SOLO se il server pubblica una versione STRETTAMENTE MAGGIORE (mai downgrade:
        # evita che un binario piu' nuovo installato a mano venga riportato indietro).
        if not remote_ver or _ver_tuple(remote_ver) <= _ver_tuple(COMPANION_VERSION):
            return  # niente da fare
        want_sha = str((info.get("sha256") or {}).get(osname) or "").lower()
        if not want_sha:
            return  # binario non ancora pubblicato per il nostro OS (es. mac) → non aggiornare

        toks = _all_char_tokens(state)
        if not toks:
            return  # non ancora collegato: riprovera' piu' tardi

        installdir = os.path.dirname(os.path.abspath(INSTALLED_BIN))
        tmp = os.path.join(installdir, ".counselor-update.tmp")
        burl = info.get("binary_url") or "/v1/companion/binary"
        data = None
        for tok in toks:
            try:
                dreq = urllib.request.Request(
                    SERVER + burl + "?os=" + osname,
                    headers={"User-Agent": "CounselorCompanion", "X-Char-Token": tok})
                with urllib.request.urlopen(dreq, timeout=120, context=ctx) as r2:
                    data = r2.read()
                break
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    continue  # token stale (chiave rinominata): prova il prossimo
                raise
        if data is None:
            return  # nessun token valido: riprovera' al prossimo giro
        with open(tmp, "wb") as fh:
            fh.write(data)

        got = hashlib.sha256(data).hexdigest().lower()
        if got != want_sha:
            print(f"[self-update] sha256 non combacia (atteso {want_sha[:12]}, letto {got[:12]}) — annullo", flush=True)
            try:
                os.remove(tmp)
            except Exception:
                pass
            return

        notify_quiet("Counselor Companion", "Aggiornamento obbligatorio in corso: si riavvia da solo tra pochi secondi.")
        if osname == "win":
            new_exe = os.path.join(installdir, "counselor-companion.new.exe")
            try:
                os.replace(tmp, new_exe)
            except Exception:
                try:
                    os.remove(tmp)
                except Exception:
                    pass
                raise
            _win_swap_restart(installdir, new_exe)   # fa os._exit(0)
        else:
            try:
                os.chmod(tmp, 0o755)
            except Exception:
                pass
            os.replace(tmp, INSTALLED_BIN)           # swap ATOMICO
            # macOS: il binario scaricato e' firmato Developer ID + hardened; dentro il bundle gestito
            # ri-firmiamo AD-HOC l'intero bundle (toglie l'hardened runtime per launchd, ri-sigilla
            # Info.plist+binario) cosi' il riavvio dentro il bundle resta stabile.
            if platform.system() == "Darwin":
                try:
                    _mac_write_info_plist()
                    _mac_codesign_adhoc()
                except Exception:
                    pass
            print(f"[self-update] aggiornato a {remote_ver} — riavvio (autostart)", flush=True)
            os._exit(0)                              # il watchdog (StartInterval/timer, WoW attivo) riavvia
    except Exception as e:
        try:
            print(f"[self-update] error: {e}", flush=True)
        except Exception:
            pass


# ---------- main ----------
def _make_tray_image():
    """Icona della tray generata con PIL (nessun file da imbarcare): disco scuro + bordo oro + 'C'."""
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((5, 5, 59, 59), fill=(26, 16, 8, 255), outline=(232, 184, 94, 255), width=3)
    d.arc((18, 15, 48, 49), start=55, end=305, fill=(232, 184, 94, 255), width=7)
    return img


def _start_tray(loop_fn, state):
    """Mostra l'icona nella tray (Win/mac/Linux) e fa 'sfoggio di se''. Il drain gira in un thread
    daemon; la tray occupa il main thread (obbligatorio su macOS). Ritorna True se la tray e' stata
    avviata (in tal caso NON va avviato un secondo loop), False se non disponibile (fallback headless).
    CRITICO: qualsiasi fallimento della tray non deve fermare la sincronizzazione."""
    # GUARDIA ANTI CRASH-LOOP: un crash a livello ObjC (macOS) non e' catturabile dal try/except
    # Python e ucciderebbe il processo -> launchd riavvia -> loop -> sync ferma. Se il giro
    # precedente e' morto entro 90s dall'avvio della tray, questo giro parte HEADLESS (sync salva).
    try:
        g = float(state.get("tray_guard_ts") or 0)
    except Exception:
        g = 0.0
    try:
        streak = int(state.get("tray_fail_streak") or 0)
    except Exception:
        streak = 0
    recent_death = bool(g and (time.time() - g) < 90)  # avvio precedente morto prima di azzerare il guard
    streak = (streak + 1) if recent_death else 0
    try:
        state["tray_fail_streak"] = streak
        save_json(STATE_PATH, state)
    except Exception:
        pass
    # Headless SOLO su loop vero (>=2 morti rapide di fila). Un singolo riavvio veloce (reinstall,
    # reboot) tollera e ritenta la tray: cosi' non si perde l'icona per un restart isolato.
    if streak >= 2:
        print("[tray] crash-loop rilevato (2+ morti rapide) -> headless, la sync continua", flush=True)
        try:
            state["tray_guard_ts"] = 0
            save_json(STATE_PATH, state)
        except Exception:
            pass
        return False
    try:
        import threading
        import pystray
    except Exception as e:  # pystray/PIL assenti (es. server headless) → headless
        print(f"[tray] non disponibile ({type(e).__name__}: {e}) — modalita' headless", flush=True)
        return False
    try:
        image = _make_tray_image()
    except Exception as e:
        print(f"[tray] immagine non creabile ({e}) — headless", flush=True)
        return False
    # Marca il guard PRIMA di toccare la tray; un thread lo azzera dopo 90s di vita sana.
    try:
        state["tray_guard_ts"] = time.time()
        save_json(STATE_PATH, state)
    except Exception:
        pass
    import threading as _th

    def _clear_guard():
        try:
            time.sleep(90)
            state["tray_guard_ts"] = 0
            state["tray_fail_streak"] = 0   # 90s di vita sana: nessun loop in corso
            save_json(STATE_PATH, state)
        except Exception:
            pass
    _th.Thread(target=_clear_guard, daemon=True).start()
    t = _th.Thread(target=loop_fn, daemon=True)
    t.start()

    global _TRAY_ICON, _TRAY_MENU_BUILDER
    import webbrowser
    Item = pystray.MenuItem

    def _open_url(u):
        def _h(icon, item):
            try:
                webbrowser.open(u)
            except Exception:
                pass
        return _h

    def _info(icon, item):
        av = state.get("addon_ver") or "?"
        notify("Counselor Companion", f"Companion v{COMPANION_VERSION}  ·  Addon v{av}")

    def _quit(icon, item):
        try:
            _set_stop(True)
        except Exception:
            pass
        try:
            icon.stop()
        except Exception:
            pass
        os._exit(0)

    def _build_menu():
        # MENU DINAMICO: rivalutato da pystray a ogni apertura (sul MAIN thread) -> i link aggiornati
        # dal thread daemon compaiono senza chiamate UI cross-thread (sicuro su macOS/AppKit).
        items = [Item("Counselor Companion", None, enabled=False),
                 Item("Info (versioni)", _info)]
        links = list(_TRAY_LINKS)
        if links:
            items.append(pystray.Menu.SEPARATOR)
            for l in links[:12]:
                u = l.get("url") or ""
                items.append(Item(l.get("label") or u, _open_url(u)))
        items.append(pystray.Menu.SEPARATOR)
        items.append(Item("Apri il sito", _open_url(SERVER), default=True))
        items.append(Item("Esci", _quit))
        return tuple(items)

    _TRAY_MENU_BUILDER = _build_menu
    # macOS: un processo NON-bundle (il nostro servizio e' il binario NUDO lanciato da launchd) ha
    # activation policy di default "Prohibited" -> NSStatusBar NON disegna NESSUNA icona (pystray
    # non la imposta). Promuoviamo l'app ad "Accessory" (UIElement): consente l'icona nella barra
    # dei menu, senza icona nel Dock, anche senza .app bundle. Va fatto sul MAIN thread (qui lo siamo).
    if platform.system() == "Darwin":
        try:
            import AppKit
            AppKit.NSApplication.sharedApplication().setActivationPolicy_(
                getattr(AppKit, "NSApplicationActivationPolicyAccessory", 1))
        except Exception as _e:
            print(f"[tray] activation policy non impostata ({type(_e).__name__}: {_e})", flush=True)
    try:
        icon = pystray.Icon("counselor", image, "Counselor Companion", pystray.Menu(_build_menu))
        _TRAY_ICON = icon
        icon.run()   # BLOCCA sul main thread finche' l'utente non esce
    except Exception as e:
        print(f"[tray] run fallito ({type(e).__name__}: {e}) — resto headless", flush=True)
    # Se la tray si chiude o fallisce, il drain prosegue nel thread: teniamo vivo il main thread.
    while t.is_alive():
        t.join(3600)
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--install", action="store_true", help="installa come servizio di background e avvia")
    ap.add_argument("--uninstall", action="store_true", help="rimuove il servizio di background")
    ap.add_argument("--status", action="store_true", help="mostra lo stato dell'installazione")
    ap.add_argument("--service", action="store_true", help="(interno) esecuzione come servizio: log su file")
    ap.add_argument("--heal", action="store_true", help="(interno) watchdog periodico legato a WoW: parte SOLO se WoW e' in esecuzione")
    ap.add_argument("--watch", action="store_true", help="drain in foreground (debug, console visibile)")
    ap.add_argument("--once", action="store_true", help="un solo ciclo e poi esce")
    ap.add_argument("--path", help="percorso esplicito di Counselor.lua (ripetibile con virgole)")
    ap.add_argument("--insecure", action="store_true", help="salta la verifica TLS (SOLO test locali)")
    args = ap.parse_args()

    # Comandi di gestione: nessuna rete, console visibile, nessun dirottamento log.
    if args.install:
        do_install(); return
    if args.uninstall:
        do_uninstall(); return
    if args.status:
        print_status(); return

    # STOP DEFINITIVO: "Esci" dal tray scrive stop_requested nello state -> le rischedulazioni
    # del servizio/watchdog (--service/--heal) escono SUBITO senza fare nulla. Un lancio
    # manuale (doppio click sull'app, --watch, --once) azzera il flag e riattiva il demone.
    if args.service or args.heal:
        if _stop_requested():
            return
    else:
        _set_stop(False)

    # Binario frozen lanciato senza comandi (doppio click) = prima esecuzione → auto-installa.
    if FROZEN and not (args.service or args.heal or args.watch or args.once or args.path):
        do_install(); return

    # WATCHDOG legato a WoW: l'autostart periodico lancia --heal. Se WoW NON e' in esecuzione il
    # Companion NON parte (il giocatore e' libero di sganciarsi col gioco chiuso). Quando WoW e'
    # aperto invece prosegue come un normale servizio (e il singleton evita doppioni).
    if args.heal and not _is_wow_running():
        print("[heal] WoW non in esecuzione — non avvio il Companion (watchdog legato a WoW).", flush=True)
        return

    # Modalita' servizio/watchdog: invisibile → log su file (indispensabile su Windows --windowed).
    if (args.service or args.heal) and FROZEN:
        setup_logging()
        # macOS: se giriamo ancora dal binario NUDO (installazione vecchia), migra al .app bundle
        # gestito e rilancia da li' (NSStatusBar stabile). No-op se gia' nel bundle. Puo' fare exit.
        _mac_migrate_to_bundle()
        # Windows/Linux: se giriamo da un percorso diverso da INSTALLED_BIN (es. cartella Download),
        # migra all'eseguibile gestito e rilancia da li' -> il self-update parte sempre. Puo' fare exit.
        _migrate_to_installed_service()

    global SSL_CTX
    SSL_CTX = build_ssl_context(insecure=args.insecure)

    if not args.once and not acquire_singleton():
        print("[info] un'altra istanza del companion e' gia' in esecuzione — esco.")
        return

    cfg = load_json(CFG_PATH, {"server": SERVER, "paths": []})
    state = load_json(STATE_PATH, {"files": {}, "char_tokens": {}})

    def resolve_paths():
        if args.path:
            return [p.strip() for p in args.path.split(",") if p.strip()]
        if cfg.get("paths"):
            return list(cfg["paths"])
        return autodetect_paths(cfg)

    print(f"Counselor Companion → {SERVER}", flush=True)
    paths = resolve_paths()
    if paths and not args.path and not cfg.get("paths"):
        cfg["paths"] = paths
        save_json(CFG_PATH, cfg)
    for p in paths:
        print(f"  watch: {p}", flush=True)

    def _loop(paths):
        # Auto-update dell'addon e del Companion all'avvio (poi di nuovo nel loop, con throttle).
        addon_autoupdate(paths, state)
        self_update(state)
        fetch_companion_links(state)   # link del menu tray (subito, cosi' il menu li ha presto)
        waited = False
        _wow_seen = False      # watchdog: spegni il Companion quando WoW si chiude (dopo averlo visto)
        _wow_gone_since = None
        while True:
            # LOOP A PROVA DI CRASH: nessun errore di un singolo ciclo deve MAI uccidere il processo
            # (su Windows non c'e' auto-restart a runtime → un'eccezione non catturata lascerebbe il
            # Companion morto fino al prossimo login). Tutto il lavoro del ciclo e' in try/except: si
            # logga e si continua al giro dopo. Vedi anche lo scheduled-task di self-heal su Windows.
            try:
                if not paths:
                    # WoW/addon non ancora presenti: NON usciamo, ri-rileviamo a ogni giro
                    # finche' il file compare (cosi' il servizio resta invisibile e vivo).
                    if not waited:
                        print("[info] Counselor.lua non ancora presente — attendo l'avvio di WoW…", flush=True)
                        waited = True
                    # Su Windows, se non troviamo nulla, chiediamo UNA volta la cartella (gate via state).
                    prompt_wow_folder_once(state, cfg)
                    paths = resolve_paths()
                    if paths and not args.path:
                        cfg["paths"] = paths
                        save_json(CFG_PATH, cfg)
                        for p in paths:
                            print(f"  watch: {p}", flush=True)
                        waited = False
                # Refresh PERIODICO dello snapshot: ogni SNAPSHOT_REFRESH_S ri-marca come
                # "da riscrivere" ogni file di cui conosciamo il token, cosi' flush_snapshot
                # riscarica /v1/snapshot (notizie/roster/disponibilita' aggiornate) anche senza
                # un nuovo sync. Best-effort, mai bloccante.
                try:
                    now_ts = time.time()
                    if now_ts - state.get("_snap_refresh_ts", 0) >= SNAPSHOT_REFRESH_S:
                        snap_tok = state.get("snap_token", {})
                        pend = state.setdefault("snap_pending", {})
                        for p in paths:
                            t = snap_tok.get(p)
                            if t and p not in pend:
                                pend[p] = t
                        state["_snap_refresh_ts"] = now_ts
                except Exception:
                    pass
                for p in paths:
                    if os.path.exists(p):
                        process_file(p, state)
                        # round-trip statistiche: scrive CounselorSnapshot quando il file e' a riposo
                        flush_snapshot(p, state)
                        # heartbeat "civetta": scrive CounselorBeat ad OGNI ciclo (anche senza pairing
                        # ne' snapshot pendente) cosi' l'addon sa che il Companion e' vivo. Vedi flush_beat.
                        flush_beat(p, state)
                # Auto-update dell'addon (throttle ~3 min) e self-update del Companion (throttle ~2h).
                addon_autoupdate(paths, state)
                self_update(state)
                send_ping(state)   # heartbeat al server (throttle ~5 min) per la dashboard diagnostica
                fetch_companion_links(state)   # aggiorna i link del tray (throttle ~5 min)
            except Exception as e:
                try:
                    print(f"[loop] errore NON fatale ({type(e).__name__}: {e}) — continuo al prossimo giro", flush=True)
                except Exception:
                    pass
            if args.once:
                break
            # AUTO-SPEGNIMENTO legato a WoW: dopo aver VISTO WoW attivo, se sparisce da oltre ~3 min
            # chiudo il Companion (il ciclo appena fatto ha gia' catturato l'eventuale SV di logout).
            # Il watchdog --heal lo riaccende da solo al prossimo avvio di WoW. In --watch/--once no.
            if (args.service or args.heal):
                try:
                    if _is_wow_running():
                        _wow_seen = True; _wow_gone_since = None
                    elif _wow_seen:
                        if _wow_gone_since is None:
                            _wow_gone_since = time.time()
                        elif time.time() - _wow_gone_since > 180:
                            print("[service] WoW chiuso — spengo il Companion (riparte col watchdog al riavvio di WoW).", flush=True)
                            break
                except Exception:
                    pass
            time.sleep(POLL_S)

    # Tray icon ("sfoggio di se'"): se disponibile, il drain gira in un thread daemon e la tray
    # occupa il main thread (richiesto da macOS). Fallback headless se la libreria manca o fallisce.
    if (args.service or args.heal or args.watch) and not args.once:
        if _start_tray(lambda: _loop(list(paths)), state):
            return
    _loop(paths)


if __name__ == "__main__":
    main()
