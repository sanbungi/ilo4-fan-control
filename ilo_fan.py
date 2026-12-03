#!/usr/bin/env python3
"""HPE DL160 Gen9 (iLO 4) fan control automation.

  ilo_fan.py status --ip IP --user USER --password PASS
  ilo_fan.py run    --ip IP --user USER --password PASS --speed 64

run: reset iLO -> wait -> ssh -> fan info -> fan p N max SPEED
Without --speed it stops after fan info. Omit --password to be prompted.
"""
import argparse
import getpass
import re
import ssl
import sys
import time
from pathlib import Path

import paramiko
import requests
import urllib3
from requests.adapters import HTTPAdapter

urllib3.disable_warnings()

# iLO 4 only speaks SHA-1 kex / ssh-rsa, which paramiko 4+ removed.
if "diffie-hellman-group14-sha1" not in paramiko.Transport._kex_info:
    sys.exit(f"paramiko {paramiko.__version__} lacks the SHA-1 algorithms iLO 4 needs; "
             'run: python -m pip install "paramiko<4"')

CONF_DIR = Path.home() / ".config" / "ilo-fan"
KNOWN_HOSTS = CONF_DIR / "known_hosts"
HERE = Path(__file__).resolve().parent
PROMPT = r"hpiLO-> ?"
BAD_OUTPUT = re.compile(r"COMMAND NOT RECOGNIZED|status=2|Invalid|not found", re.I)


class LegacyTLS(HTTPAdapter):
    """iLO 4 has a 1024-bit self-signed certificate."""

    def init_poolmanager(self, *args, **kwargs):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
        kwargs["ssl_context"] = ctx
        return super().init_poolmanager(*args, **kwargs)


def http():
    s = requests.Session()
    s.verify = False
    s.mount("https://", LegacyTLS())
    return s


def get_creds(args):
    password = args.password
    if password is None:
        password = getpass.getpass("iLO password: ")
    return {"ip": args.ip, "user": args.user, "password": password}


def base(creds):
    return f"https://{creds['ip']}"


def with_retry(fn, tries=5, delay=10):
    """iLO's web server stalls now and then; retry only connection errors."""
    for i in range(1, tries + 1):
        try:
            return fn()
        except requests.RequestException as e:
            if i == tries:
                raise
            print(f"iLO not responding ({type(e).__name__}), retry {i}/{tries - 1}")
            time.sleep(delay)


def web_login(s, creds):
    r = with_retry(
        lambda: s.post(
            f"{base(creds)}/json/login_session",
            json={
                "method": "login",
                "user_login": creds["user"],
                "password": creds["password"],
            },
            timeout=30,
        )
    )
    key = r.json().get("session_key") if r.ok else None
    if not key:
        sys.exit(f"Web login failed (HTTP {r.status_code})")
    s.cookies.set("sessionKey", key, domain=creds["ip"])
    print("Web login OK")
    return key


def web_logout(s, creds, key):
    try:
        s.post(
            f"{base(creds)}/json/login_session",
            json={"method": "logout", "session_key": key},
            timeout=15,
        )
        print("Web logout OK")
    except requests.RequestException as e:
        print(f"Web logout failed: {type(e).__name__}")


def cmd_status(args):
    creds = get_creds(args)
    s = http()
    key = web_login(s, creds)
    try:
        t = with_retry(lambda: s.get(f"{base(creds)}/json/health_temperature", timeout=30)).json()
        f = with_retry(lambda: s.get(f"{base(creds)}/json/health_fans", timeout=30)).json()
    finally:
        web_logout(s, creds, key)
    print("--- temperature (C): label current / caution / critical")
    for x in t.get("temperature", []):
        if x.get("status") not in ("OP_STATUS_ABSENT", None):
            print(f"{x.get('label', '?'):<28} {x.get('currentreading')} / "
                  f"{x.get('caution')} / {x.get('critical')}  {x.get('status')}")
    print("--- fans")
    for x in f.get("fans", []):
        print({k: v for k, v in x.items() if k in ("label", "status", "speed", "speed_unit", "zone")})


def reset_ilo(creds):
    s = http()
    key = web_login(s, creds)
    r = with_retry(
        lambda: s.post(
            f"{base(creds)}/json/ilo_status",
            json={"method": "reset_ilo", "cause": "diags", "session_key": key},
            timeout=30,
        )
    )
    if not r.ok:
        web_logout(s, creds, key)
        sys.exit(f"Reset failed (HTTP {r.status_code}): {r.text[:200]}")
    print("Reset requested; the session ends with it")


def wait_for_ilo(creds, settle):
    """Poll HTTPS only: touching port 22 could count as a failed SSH attempt."""
    s = http()
    start = time.time()
    time.sleep(20)
    while time.time() - start < 300:
        try:
            if s.get(f"{base(creds)}/json/login_session", timeout=5).ok:
                print(f"iLO web is back after {time.time() - start:.0f}s; settling {settle}s")
                time.sleep(settle)
                return
        except requests.RequestException:
            pass
        time.sleep(5)
    sys.exit("iLO did not come back within 300s")


class SshTimeout(Exception):
    pass


class SshEOF(Exception):
    pass


class Shell:
    """A minimal pexpect-like wrapper over a paramiko interactive channel."""

    def __init__(self, client, chan, log):
        self.client, self.chan, self.log = client, chan, log
        self.buf = ""
        self.before = ""

    def sendline(self, line):
        self.chan.send(line + "\r")

    def expect(self, pattern, timeout=30):
        rx = re.compile(pattern)
        end = time.time() + timeout
        while True:
            m = rx.search(self.buf)
            if m:
                self.before = self.buf[:m.start()]
                self.buf = self.buf[m.end():]
                return
            if self.chan.recv_ready():
                data = self.chan.recv(65536).decode("utf-8", "replace")
                self.log.write(data)  # output only, so the password never reaches the log
                self.log.flush()
                self.buf += data
                continue
            if self.chan.closed or self.chan.exit_status_ready():
                raise SshEOF()
            if time.time() > end:
                raise SshTimeout()
            time.sleep(0.05)

    def isalive(self):
        return not self.chan.closed

    def close(self, force=True):
        self.client.close()


def ssh_open(creds, log):
    CONF_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    KNOWN_HOSTS.touch(exist_ok=True)
    client = paramiko.SSHClient()
    client.load_host_keys(str(KNOWN_HOSTS))
    # accept-new: unknown keys are saved, changed keys raise BadHostKeyException
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(creds["ip"], username=creds["user"], password=creds["password"],
                       timeout=20, banner_timeout=30, auth_timeout=30,
                       look_for_keys=False, allow_agent=False)
        chan = client.invoke_shell(width=200, height=50)
        c = Shell(client, chan, log)
        c.expect(PROMPT, timeout=30)
        return c
    except paramiko.BadHostKeyException:
        client.close()
        sys.exit(f"iLO host key changed; check it and remove the old entry from {KNOWN_HOSTS}")
    except (paramiko.SSHException, OSError, SshTimeout, SshEOF) as e:
        print(f"SSH error: {type(e).__name__}: {e}")
        client.close()
        return None


def ilo_cmd(c, line, timeout=30):
    c.sendline(line)
    c.expect(PROMPT, timeout=timeout)
    return c.before.replace("\r", "").split("\n", 1)[-1].strip()


def fan_info_ok(out):
    return bool(out) and not BAD_OUTPUT.search(out) and bool(re.search(r"\d", out))


def parse_pids(text):
    pids = []
    for part in text.split(","):
        a, _, b = part.partition("-")
        pids += range(int(a), int(b or a) + 1)
    return pids


def cmd_run(args):
    if args.speed is not None and not 0 <= args.speed <= 255:
        sys.exit("--speed must be 0-255")
    creds = get_creds(args)
    with open(HERE / "ilo_fan.log", "a", encoding="utf-8") as log:
        for attempt in range(1, args.retries + 1):
            print(f"=== attempt {attempt}/{args.retries}")
            if not args.no_reset or attempt > 1:
                reset_ilo(creds)
                wait_for_ilo(creds, args.settle)
            c = ssh_open(creds, log)
            if c is None:
                print("SSH login failed; starting over from the reset")
                continue
            try:
                out = ilo_cmd(c, "fan info")
                print(out)
                if not fan_info_ok(out):
                    print("fan info unavailable; starting over from the reset")
                    continue
                print("fan info OK")
                if args.speed is not None:
                    for pid in parse_pids(args.pids):
                        line = f"fan p {pid} max {args.speed}"
                        print(f"> {line}\n{ilo_cmd(c, line)}")
                    print(ilo_cmd(c, "fan info"))
                return
            except (SshTimeout, SshEOF, paramiko.SSHException, OSError) as e:
                print(f"SSH session dropped ({type(e).__name__}); starting over")
            finally:
                if c.isalive():
                    c.sendline("exit")
                c.close(force=True)
    sys.exit("Gave up: fan info never became available")


def main():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--ip", required=True)
    common.add_argument("--user", required=True)
    common.add_argument("--password", help="omit to be prompted")
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", parents=[common]).set_defaults(fn=cmd_status)
    r = sub.add_parser("run", parents=[common])
    r.add_argument("--speed", type=int, help="0-255; omit to only check fan info")
    r.add_argument("--pids", default="0-6", help="PWM numbers (default: 0-6)")
    r.add_argument("--retries", type=int, default=3)
    r.add_argument("--settle", type=int, default=30, help="seconds after web is back")
    r.add_argument("--no-reset", action="store_true", help="skip the first reset")
    r.set_defaults(fn=cmd_run)
    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
