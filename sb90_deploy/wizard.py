"""Building blocks for each app's setup.py (.env wizard).

The app keeps its own setup.py, because the questions differ (Bluz's databases,
peek-a-boo's VNC and Mattermost, madash's Prometheus). What is shared is
everything around the questions:

* existing values are offered as defaults, and secrets are kept, not rotated;
* keys the wizard does not own (<APP>_VERSION from install, HIVE_NETWORK_NAME
  from link-hive) survive a re-run;
* the domain / bind-IP / port questions (Bluz#412's shared-host logic);
* TLS (tls.py) and Hive SSO registration (hive.py);
* the break-glass user, a local login for when Hive is offline.

Typical use:

    w = Wizard(app_spec_or_name)
    domain = w.domain()
    w.ports()
    w.tls(domain, ssl_dir="nginx/ssl")
    hive_url = w.ask("NEXT_PUBLIC_HIVE_URL", "Hive URL", default="https://chive.bis.net")
    w.generated("NEXTAUTH_SECRET")
    w.sso(hive_url, redirect_uri=w.url + "/api/auth/callback/hive")
    w.break_glass()
    w.write()

`SB90_WIZARD_DEFAULTS=1` answers every question with its default — for CI.

`SB90_WIZARD_MISSING_ONLY=1` (set by install/update on a host that already has
a .env) asks only what that .env lacks: a keyed question whose key is present
keeps its value silently, and an unkeyed one takes its default, which apps
derive from the existing values. A release whose wizard grew a question thus
asks it once on upgrade instead of never. `confirm(..., key=K)` marks a gate
whose answer is recorded in K, so it is asked exactly when K is new.
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import string
from collections import OrderedDict
from collections.abc import Callable

from . import envfile, hive, prompts, tls
from .console import paint, say
from .spec import SPEC_FILE, AppSpec

MISSING_ONLY_ENV = "SB90_WIZARD_MISSING_ONLY"


def hex_key(n_bytes: int = 32) -> str:
    return secrets.token_hex(n_bytes)


def b64_key(n_bytes: int = 32) -> str:
    return base64.b64encode(secrets.token_bytes(n_bytes)).decode()


def password(length: int = 32) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


VAULT_HANDOFF_HIVE_URL = "VAULT_HANDOFF_HIVE_URL"


def hive_issuer(hive_url: str) -> str:
    """Hive's SSO issuer (its OIDC_ISS_ENDPOINT, `HIVE_HOSTNAME/api/core/sso`)
    for the Hive URL apps sign in with."""
    return f"{hive_url.strip().rstrip('/')}/api/core/sso"


BREAK_GLASS_USERNAME = "BREAK_GLASS_USERNAME"
BREAK_GLASS_PASSWORD_HASH = "BREAK_GLASS_PASSWORD_HASH"


def scrypt_hash(secret: str, n: int = 16384, r: int = 8, p: int = 1) -> str:
    """`scrypt:<N>:<r>:<p>:<salt>:<key>`, base64url without padding.

    The format @ramot-systems-inc/hive-nextauth checks break-glass logins against.
    `:` rather than `$`, because Docker Compose interpolates `$` in .env.
    """

    def b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    salt = secrets.token_bytes(16)
    key = hashlib.scrypt(secret.encode(), salt=salt, n=n, r=r, p=p, dklen=64)
    return f"scrypt:{n}:{r}:{p}:{b64(salt)}:{b64(key)}"


class Wizard:
    def __init__(self, app: AppSpec | str | None = None, env_path: str = ".env"):
        if app is None and os.path.isfile(SPEC_FILE):
            app = AppSpec.load(SPEC_FILE)
        self.spec = app if isinstance(app, AppSpec) else None
        self.display_name = self.spec.display_name if self.spec else (app or "the app")
        # The app's own short name (bluz / madash / peekaboo), for example hostnames.
        self.app_name = self.spec.name if self.spec else (app or "")
        self.env_path = env_path
        self.existing = envfile.read(env_path)
        self.values: OrderedDict[str, str] = OrderedDict()
        self.defaults_only = os.environ.get("SB90_WIZARD_DEFAULTS") == "1"
        self.missing_only = os.environ.get(MISSING_ONLY_ENV) == "1" and bool(
            self.existing
        )
        self.url = ""
        say(f"Starting {self.display_name} interactive environment setup...")
        if self.missing_only:
            say("Existing .env found: asking only for settings it does not have yet.")

    # -- primitives ------------------------------------------------------------

    def _settled(self, key: str | None) -> bool:
        """Missing-only mode, and this question needs no asking."""
        return self.missing_only and (key is None or key in self.existing)

    def _input(self, message: str, default: str = "") -> str:
        if self.defaults_only:
            say(f"{message} [{default}]" if default else message)
            return default
        return prompts.text(message, default)

    def set(self, key: str, value: str) -> str:
        self.values[key] = value
        return value

    def prev(self, key: str, default: str = "") -> str:
        return self.existing.get(key) or default

    def ask(
        self, key: str | None, message: str, default: str = "", required: bool = False
    ) -> str:
        if self._settled(key):
            # The recorded answer verbatim, even when blank: prev() would swap
            # a deliberately empty optional value for the default.
            value = self.existing[key] if key else default
            if value or not required:
                return self.set(key, value) if key else value
        default = self.prev(key, default) if key else default
        answer = self._input(message, default)
        while required and not answer:
            if self.defaults_only:
                raise SystemExit(
                    f"{message}: required, and there is no default to use."
                )
            say(paint("yellow", "  A value is required."))
            answer = self._input(message)
        return self.set(key, answer) if key else answer

    def ask_secret(self, key: str, message: str) -> str:
        """Blank keeps the existing value."""
        if self.defaults_only or (key in self.existing and self._settled(key)):
            return self.set(key, self.prev(key))
        keep = " (blank = keep existing)" if self.prev(key) else ""
        answer = prompts.secret(f"{message}{keep}")
        return self.set(key, answer or self.prev(key))

    def confirm(
        self, message: str, default: bool = False, key: str | None = None
    ) -> bool:
        """`key`: the .env key that records this answer (e.g. ACME_DIRECTORY_URL
        for "use ACME?"). In missing-only mode the question is asked only when
        that key is new; an unkeyed confirm takes its default."""
        if self._settled(key):
            return default
        if self.defaults_only:
            say(f"{message} [{'Y/n' if default else 'y/N'}]")
            return default
        return prompts.confirm(message, default)

    def keep(self, key: str, default: str = "") -> str:
        return self.set(key, self.prev(key, default))

    def generated(self, key: str, factory: Callable[[], str] = hex_key) -> str:
        """Existing value, or a fresh one: secrets are never rotated by a re-run."""
        return self.set(key, self.prev(key) or factory())

    # -- shared questions -----------------------------------------------------

    def domain(
        self,
        message: str | None = None,
        example: str | None = None,
        key: str | None = None,
        default: str = "",
    ) -> str:
        """Domain for the app; sets NEXTAUTH_URL (port-aware once ports() ran)."""
        previous = self.existing.get("NEXTAUTH_URL", "")
        from_url = (
            previous.replace("https://", "")
            .replace("http://", "")
            .split(":")[0]
            .rstrip("/")
        )
        default = from_url or default
        if key:
            default = self.prev(key, default)
        example = example or f"{self.app_name or 'bluz'}.bis.net"
        message = message or f"Domain name for {self.display_name} (e.g. {example})"
        domain = self.ask(key, message, default, required=True)
        self._set_url(domain)
        self._domain = domain
        return domain

    def _set_url(self, domain: str) -> None:
        port = self.values.get(self.spec.https_port_var, "443") if self.spec else "443"
        self.url = f"https://{domain}" + ("" if port in ("", "443") else f":{port}")
        self.set("NEXTAUTH_URL", self.url)

    def ports(self, default_bind: str = "0.0.0.0") -> None:
        """Where the proxy publishes. Defaults bind every address on :80/:443,
        right when the app has its own host. Sharing a machine with another web
        stack is the case that needs a decision (Bluz#412)."""
        if not self.spec:
            raise ValueError("ports() needs the app spec (app.json)")
        bind_var, http_var, https_var = (
            self.spec.bind_ip_var,
            self.spec.http_port_var,
            self.spec.https_port_var,
        )
        bind_ip = self.prev(bind_var, default_bind)
        http_port = self.prev(http_var, "80")
        https_port = self.prev(https_var, "443")
        shares = self.confirm(
            "Is another web server (e.g. a local Hive stack) already using "
            "ports 80/443 on this machine?",
            default=http_port != "80" or self.prev(bind_var, "0.0.0.0") != "0.0.0.0",
        )
        if shares:
            say(
                paint(
                    "yellow",
                    "\nGiving the app its own ports is the portable way to share a host.\n"
                    "Binding a separate loopback IP also works on Linux, but on Windows it\n"
                    "needs an admin-added loopback alias AND the other stack must stop\n"
                    "binding 0.0.0.0 - Docker Desktop reserves published ports by number.",
                )
            )
            http_port = self.ask(
                None,
                f"HTTP port ({http_var})",
                http_port if http_port != "80" else "8080",
            )
            https_port = self.ask(
                None,
                f"HTTPS port ({https_var})",
                https_port if https_port != "443" else "8443",
            )
            bind_ip = self.ask(
                None, f"Bind address ({bind_var}, 0.0.0.0 = all interfaces)", bind_ip
            )
        else:
            # Own host: publish on every interface. Don't carry over a loopback
            # bind or custom ports from an earlier shared-host answer.
            bind_ip, http_port, https_port = "0.0.0.0", "80", "443"
        self.set(bind_var, bind_ip)
        self.set(http_var, http_port)
        self.set(https_var, https_port)
        if getattr(self, "_domain", None):
            self._set_url(self._domain)

    def tls(
        self,
        hostname: str,
        ssl_dir: str = "nginx/ssl",
        cert_name: str = "cert.pem",
        key_name: str = "key.pem",
    ) -> None:
        alt = []
        if self.spec:
            bind_ip = self.values.get(self.spec.bind_ip_var, "0.0.0.0")
            if bind_ip not in ("0.0.0.0", ""):
                alt.append(bind_ip)
        tls.ensure_certificate(ssl_dir, hostname, cert_name, key_name, alt)

    def sso(
        self,
        hive_url: str,
        redirect_uri: str | None = None,
        service_name: str | None = None,
        id_key: str = "HIVE_CLIENT_ID",
        secret_key: str = "HIVE_CLIENT_SECRET",
    ) -> None:
        """Register (or keep) the app's Hive SSO application."""
        service_name = service_name or self.display_name
        redirect_uri = redirect_uri or f"{self.url}/api/auth/callback/hive"
        client_id, client_secret = self.prev(id_key), self.prev(secret_key)
        register = True
        if client_id and client_secret and client_id != hive.MANUAL:
            register = self.confirm(
                "Existing Hive SSO credentials found. Re-register?", False
            )
        if register and self.defaults_only:
            client_id = client_secret = hive.MANUAL
        elif register:
            say(f"Registering {service_name} SSO service with Hive at {hive_url}...")
            client_id, client_secret = hive.register_sso(
                service_name, hive_url, redirect_uri, self.confirm
            )
        self.set(id_key, client_id)
        self.set(secret_key, client_secret)

    def hive_attestation(
        self, hive_url: str, hive_url_key: str = "NEXT_PUBLIC_HIVE_URL"
    ) -> str:
        """Turn on vault-handoff's Hive key attestation: VAULT_HANDOFF_HIVE_URL,
        derived from the Hive URL, so nothing is asked. It follows a changed
        Hive URL; a value the operator set by hand (one the previous Hive URL
        does not explain) is kept. Call it only in apps that put the user's
        Hive token in the vault principal (`hiveToken`), or hand-off requests
        get "sign in again". Returns the value ("" without a Hive URL).
        """
        current = self.prev(VAULT_HANDOFF_HIVE_URL)
        previous_hive = self.prev(hive_url_key)
        if current and not (previous_hive and current == hive_issuer(previous_hive)):
            return self.keep(VAULT_HANDOFF_HIVE_URL)
        if not hive_url.strip():
            return ""
        return self.set(VAULT_HANDOFF_HIVE_URL, hive_issuer(hive_url))

    def mattermost_bot(
        self,
        username: str | None = None,
        *,
        display_name: str = "",
        description: str = "",
        channel_url: str = "",
        icon_path: str | object | None = None,
        token_key: str = "MATTERMOST_ACCESS_TOKEN",
        url_key: str = "MATTERMOST_URL",
    ):
        """Create/configure a Mattermost bot account and save its access token."""
        from . import mattermost

        return mattermost.configure_bot(
            self,
            username=username or self.app_name or "bot",
            display_name=display_name or self.display_name,
            description=description,
            channel_url=channel_url,
            icon_path=icon_path,  # type: ignore[arg-type]
            token_key=token_key,
            url_key=url_key,
        )

    def break_glass(self, default_username: str = "breakglass") -> str | None:
        """The break-glass user: a local Admin login for when Hive is offline.

        Writes BREAK_GLASS_USERNAME and BREAK_GLASS_PASSWORD_HASH (scrypt).
        Prompts for the password (blank auto-generates one and prints it once);
        only its hash reaches .env. A re-run keeps it unless asked to rotate.
        Returns the new password, or None when the old one was kept.
        """
        username = self.ask(
            BREAK_GLASS_USERNAME,
            "Break-glass username, for signing in while Hive is offline "
            "(BREAK_GLASS_USERNAME)",
            default_username,
            required=True,
        )
        if self.prev(BREAK_GLASS_PASSWORD_HASH) and not self.confirm(
            "Rotate the break-glass password?", False
        ):
            self.keep(BREAK_GLASS_PASSWORD_HASH)
            return None

        if self.defaults_only:
            secret = password(24)
            self.set(BREAK_GLASS_PASSWORD_HASH, scrypt_hash(secret))
            # CI: the log is not a vault. Nobody needs this password.
            say("Break-glass password generated (not shown in defaults-only mode).")
            return secret

        chosen = prompts.secret("Break-glass password (blank to auto-generate)")
        if chosen:
            self.set(BREAK_GLASS_PASSWORD_HASH, scrypt_hash(chosen))
            say(paint("green", f"Break-glass password set for {username}."))
            return chosen

        secret = password(24)
        self.set(BREAK_GLASS_PASSWORD_HASH, scrypt_hash(secret))
        line = "=" * 64
        say(paint("yellow", line))
        say(
            paint(
                "yellow", f"  Break-glass login for {self.display_name} (Hive offline)"
            )
        )
        say(f"    username: {username}")
        say(f"    password: {paint('green', secret)}")
        say(paint("yellow", "  Save it in your password vault NOW. It is shown once;"))
        say(paint("yellow", "  .env keeps only a hash. Re-run setup to rotate it."))
        say(paint("yellow", line))
        return secret

    # -- output ---------------------------------------------------------------

    def write(self) -> str:
        """Write .env: the wizard's keys, then every existing key it did not own."""
        merged = OrderedDict(self.values)
        for key, value in self.existing.items():
            merged.setdefault(key, value)
        envfile.write(self.env_path, merged)
        path = os.path.abspath(self.env_path)
        say(paint("green", f"Successfully generated {path}"))
        return path
