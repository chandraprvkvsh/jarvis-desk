"""What the screen feature may touch. Defaults err towards refusing; each rule exists because of a way a spoken
"click" could do damage or be turned against the user."""

from __future__ import annotations

import os
import re

from .. import platform as _plat
from ..router import SENSITIVE_APPS
from .elements import CLICKABLE_ROLES, FOCUSABLE_ROLES, ROW_ROLES, SECURE_SUBROLES, Element, fold


def _app_name(app: str) -> str:
    """The comparison form of an app name: look-alike and invisible characters folded away, no ".app", no padding."""
    name = " ".join(re.sub(r"[^\w\s-]", " ", fold(app), flags=re.UNICODE).split())
    return name.removesuffix(" app").strip() if name.endswith(" app") and len(name) > 4 else name


# Apps where a stray click can expose or change secrets. Terminals, Settings and similar come from the router's list.
DENY_APPS = frozenset(_app_name(x) for x in SENSITIVE_APPS) | {_app_name(x) for x in (
    "1password", "1password 7", "bitwarden", "dashlane", "lastpass", "keepassxc", "keeper", "nordpass", "proton pass",
    "keychain access", "passwords", "authy", "microsoft authenticator", "enpass", "roboform", "logmeonce", "zoho vault",
    "myki", "psono", "buttercup", "strongbox", "secrets", "proton pass", "protonpass", "nordpass", "apple passwords",
    # editors with an integrated terminal: a click there can run a command, so they count as terminals
    "visual studio code", "code", "code - insiders", "vscodium", "cursor", "windsurf", "zed", "positron", "trae",
    # the system apps under their localised names (a name with no bundle id must not slip past the list)
    "systemeinstellungen", "reglages systeme", "ajustes del sistema", "preferencias del sistema",
    "impostazioni di sistema", "systeminstellingen", "ajustes do sistema", "configuracoes do sistema",
    "システム設定", "システム環境設定", "系统设置", "系統設定", "시스템 설정", "системные настройки",
    "kennworter", "mots de passe", "contrasenas", "password", "パスワード", "密码", "비밀번호",
    "aktivitatsanzeige", "moniteur d activite", "monitor de actividad", "monitoraggio attivita", "活動モニタ",
    "schlusselbundverwaltung", "trousseau d acces", "acceso a llaveros", "accesso portachiavi",
)}  # fmt: skip
DENY_BUNDLE_PARTS = ("1password", "bitwarden", "dashlane", "lastpass", "keepass", "keychain", "authenticator", "enpass",
                     "roboform", "protonpass", "nordpass", "strongbox", "microsoft.vscode", "vscodium", "windsurf",
                     "todesktop.230313mzl4w4u92", "dev.zed.", "sinew.enpass")  # fmt: skip
DENY_BUNDLES = frozenset({  # by bundle id too: a localised app name ("Systemeinstellungen") is not in the name list
    "com.apple.terminal", "com.apple.systempreferences", "com.apple.passwords", "com.apple.activitymonitor",
    "com.apple.console", "com.apple.diskutility", "com.apple.scripteditor2", "com.apple.automator",
    "com.apple.shortcuts", "com.apple.keychainaccess", "com.googlecode.iterm2", "com.mitchellh.ghostty",
    "dev.warp.warp-stable", "net.kovidgoyal.kitty", "org.alacritty", "com.github.wez.wezterm",
    # system agents that show consent, credential and notification dialogs
    "com.apple.usernotificationcenter", "com.apple.securityagent", "com.apple.coreservices.uiagent",
    "com.apple.loginwindow",
})  # fmt: skip

# Linux: the same protections by app id (lower-cased window class / AT-SPI app name). Terminals, settings, password
# managers, authentication prompts and lock screens are never clicked.
DENY_APPS = DENY_APPS | {_app_name(x) for x in _plat.LINUX_TERMINALS | _plat.LINUX_DENY_APPS | _plat.LINUX_NEVER_TYPE}
DENY_BUNDLES = DENY_BUNDLES | _plat.LINUX_TERMINALS | _plat.LINUX_DENY_APPS | _plat.LINUX_NEVER_TYPE

# A control whose label contains one of these does something hard to undo, costs money or shares data: the spoken
# click is not enough, the user has to confirm it (the prompt is written by this code, not by the screen).
CONFIRM_WORDS = frozenset({
    "send", "delete", "remove", "erase", "trash", "discard", "buy", "purchase", "pay", "order", "checkout", "submit",
    "post", "publish", "share", "invite", "transfer", "withdraw", "install", "uninstall", "allow", "authorize",
    "grant", "accept", "agree", "sign", "signout", "signin", "logout", "login", "reset", "empty", "confirm",
    "subscribe", "unsubscribe", "donate", "approve", "reject", "block", "unlock", "replace", "overwrite", "restore",
    "revert", "quit", "disable", "buynow", "paynow",
    # credentials: filling or revealing them in whatever page is in front
    "fill", "autofill", "password", "passkey", "passcode", "pincode",
    # the same ideas in the languages an app or page may use (accents are folded away before the comparison); a script
    # this list cannot read at all (Cyrillic, CJK, Arabic ...) is held by its own rule in confirm_reason
    "loschen", "entfernen", "senden", "absenden", "bezahlen", "kaufen", "bestellen", "zahlen", "freigeben",
    "supprimer", "effacer", "envoyer", "payer", "acheter", "commander", "valider", "partager", "retirer",
    "eliminar", "borrar", "enviar", "pagar", "comprar", "compartir", "quitar", "suprimir", "excluir", "apagar",
    "eliminare", "elimina", "cancellare", "inviare", "invia", "pagare", "acquista", "acquistare", "condividi",
    "verwijderen", "verwijder", "verzenden", "betalen", "kopen", "delen",
    "uberweisen", "abmelden", "anmelden", "bestatigen", "akzeptieren", "zustimmen", "veroffentlichen",
    "aceptar", "confirmar", "permitir", "autorizar", "instalar", "reemplazar", "sobrescribir", "restablecer",
    "publicar", "suscribirse", "accepter", "confirmer", "autoriser", "installer", "remplacer", "ecraser",
    "reinitialiser", "publier", "quitter", "accetta", "conferma", "autorizza", "installa", "sostituisci",
    "sovrascrivi", "pubblica", "paga", "aceitar", "substituir", "compartilhar", "accepteren", "bevestigen",
    "toestaan", "installeren", "vervangen", "publiceren", "aanmelden", "zaplatit", "odeslat", "smazat", "potvrdit",
    "wyslij", "usun", "zaplac", "potwierdz", "zaakceptuj", "betala", "skicka", "radera", "godkann", "bekrafta",
    "gonder", "onayla",
})  # fmt: skip
# "format" alone is not here: "Show Format Bar" only styles text. Erasing a disk says one of these instead.
CONFIRM_PHRASES = ("log out", "sign out", "log in", "sign in", "empty trash", "place order", "buy now",
                   "cerrar sesion", "iniciar sesion", "se deconnecter", "se connecter", "fermer la session",
                   "don t save", "dont save", "do not save", "force quit", "turn off", "format disk", "format drive",
                   "format volume", "full disk access", "auto fill", "pin code", "verification code", "one time",
                   "2fa", "two factor")  # fmt: skip

# A system privacy/permission prompt: every click in it grants or refuses something, so each one is confirmed.
PERMISSION_BUNDLES = frozenset({"com.apple.securityagent", "com.apple.usernotificationcenter", "com.apple.tccd"})
PERMISSION_TITLE = re.compile(r"would like to|wants to|\baccess\b|permission", re.I)
_GRANT_WORDS = frozenset({"ok", "okay", "allow", "continue", "yes"})

_LONG_WORDS = tuple(w for w in CONFIRM_WORDS if len(w) >= 6) + ("send",)  # safe to find inside a longer string
_LONG_RE = re.compile("|".join(sorted(map(re.escape, _LONG_WORDS), key=len, reverse=True)))  # one pass, not 150

# Inside a dialog, sheet or alert every press answers a question ("Yes", "OK", "Run", "Open Anyway"), so each needs a
# code, except these: they only back out. Anything else is held, so no list of risky words has to be complete there.
SAFE_IN_DIALOG = frozenset({
    "cancel", "close", "dismiss", "not now", "no thanks", "later", "remind me later", "learn more", "help", "details",
    "show details", "hide details", "back", "ask later", "maybe later",
})  # fmt: skip

# A window title that suggests money or credentials: every click in it needs confirmation, whatever the label.
SENSITIVE_TITLE = re.compile(
    r"\b(bank|banking|paypal|venmo|wallet|coinbase|binance|credit card|payment|checkout|password|passkey|2fa|"
    r"login|log in|sign in|invoice)\b",
    re.I,
)


def _env_list(name: str) -> set[str]:
    return {fold(x).strip() for x in os.environ.get(name, "").split(",") if x.strip()}


def _env_set(name: str) -> bool:
    return name in os.environ


def app_refusal(app: str, bundle: str) -> str | None:
    """Why the screen feature will not act in this app, or None. JARVIS_SCREEN_APPS (comma list) turns it into an
    allow-list; JARVIS_SCREEN_DENY adds to the deny-list."""
    name, bid = _app_name(app), fold(bundle).strip()
    if not name and not bid:
        return "I can't tell which app is in front"
    extra = _env_list("JARVIS_SCREEN_DENY")
    if (name in DENY_APPS or bid in DENY_BUNDLES or name in extra or bid in extra
            or any(p in bid for p in DENY_BUNDLE_PARTS)):  # fmt: skip
        return f"I don't click in {app or bundle}"
    if _env_set("JARVIS_SCREEN_APPS"):  # set but empty or blank means nothing is allowed, never "everything"
        allowed = _env_list("JARVIS_SCREEN_APPS")
        if name not in allowed and bid not in allowed:
            return f"{app or bundle} is not on the allowed list"
    return None


def element_refusal(e: Element) -> str | None:
    if e.subrole in SECURE_SUBROLES:
        return "that is a password field"
    return None


def _unreadable_script(folded: str) -> bool:
    """Letters from a script (Cyrillic, CJK, Arabic ...) that the word lists above cannot check."""
    return any(c.isalpha() and not c.isascii() for c in folded)


def model_refusal(window_title: str = "", bundle: str = "", secure_window: bool = False,
                  truncated: bool = False) -> str | None:  # fmt: skip
    """Why this window's contents must not be sent to the model (the candidate list for the ranker, or a screenshot for
    vision), or None. Decided BEFORE any model call: a bank, sign-in or permission window, a password field or a
    window that was only partly read stays on this Mac; the match then rests on names alone."""
    if SENSITIVE_TITLE.search(window_title):
        return "it looks like money or sign-in"
    if secure_window:
        return "it has a password field"
    if bundle.strip().lower() in PERMISSION_BUNDLES or PERMISSION_TITLE.search(window_title):
        return "it is a permission prompt"
    if truncated:
        return "I could only read part of it"
    return None


def confirm_reason(e: Element, window_title: str = "", inferred: bool = False, bundle: str = "",
                   secure_window: bool = False, truncated: bool = False,
                   dialog_window: bool = False, unnamed_ok: bool = False) -> str | None:  # fmt: skip
    """Why this click needs an explicit spoken confirmation first, or None. `secure_window`: the window holds a password
    field. `truncated`: the window was only partly read (a decoy could hide the real control past the read budget).
    `dialog_window`: the window is itself a dialog or sheet. `unnamed_ok`: the pick is a model or vision guess, which
    gets its own "I am guessing" confirmation, so a missing name is not a second reason."""
    raw = " ".join((*e.names(), e.full_text))
    folded = fold(raw)  # once: folding is the expensive part of this function
    labels = " ".join(re.findall(r"[a-z0-9]+", folded))  # "Log  in" and "don't save" -> "log in", "don t save"
    # Words three ways: plain, lower-cased whole tokens, and camelCase split ("DeleteAll" is two words). Mixed case
    # like "bUY" is a single word whose split ("b", "UY") would hide it, so the unsplit lower-case token counts too.
    words = set(re.findall(r"[a-z]+", labels))
    words |= set(re.findall(r"[a-z]+", fold(re.sub(r"(?<=[a-z])(?=[A-Z])", " ", raw))))
    words |= set(re.findall(r"[a-z]+", re.sub(r"[^\w\s]|_", "", folded)))  # "Al-low", "Er<invisible>ase": joined
    squashed = re.sub(r"[^a-z]", "", labels)  # "S end", "d-e-l-e-t-e": spacing tricks do not hide a word
    if any(ord(c) > 127 and c.isalpha() for c in raw) and any(c.isascii() and c.isalpha() for c in raw):
        return "its name mixes alphabets"  # look-alikes AND accents beside plain letters: "Allowǰ" is not "Allow"
    if (words & CONFIRM_WORDS or any(f" {p} " in f" {labels} " for p in CONFIRM_PHRASES)
            or _LONG_RE.search(squashed)):  # fmt: skip
        return "it looks irreversible"
    if e.clipped:
        return "its name is too long for me to check"  # a risky word may sit past what was read
    if e.role in CLICKABLE_ROLES and not e.names() and not e.full_text and not unnamed_ok:
        return "it has no name"  # only a position can reach it: that is a guess
    if (e.role in CLICKABLE_ROLES and e.names() and not unnamed_ok
            and not re.search(r"[a-z0-9]", fold(" ".join(e.names())))):  # fmt: skip
        return "its name is only symbols"  # an emoji or arrow says nothing a word list can check
    if e.subrole == "CloseButton":
        return "closing a window can lose unsaved work"
    if _unreadable_script(folded):
        return "its name is in a script I can't check"
    if (e.in_dialog or dialog_window) and e.role not in FOCUSABLE_ROLES | ROW_ROLES:
        own = " ".join(re.findall(r"[a-z0-9]+", fold(e.label)))
        if own not in SAFE_IN_DIALOG:
            return "it answers a question box"
    if bundle.strip().lower() in PERMISSION_BUNDLES:
        return "this is a system permission prompt"
    if PERMISSION_TITLE.search(window_title) and words & _GRANT_WORDS:
        return "it grants a permission"
    if SENSITIVE_TITLE.search(window_title):
        return "this window looks like money or sign-in"
    if secure_window:
        return "this window has a password field"
    if truncated:
        return "I could only read part of this window"
    if inferred:
        return "I am guessing which control you mean"
    return None
