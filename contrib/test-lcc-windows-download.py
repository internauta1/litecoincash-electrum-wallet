"""Exercise the anonymous release download and zero-argument Windows GUI on mainnet."""

import hashlib
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
from tempfile import TemporaryDirectory
import time
from urllib.request import Request, urlopen

import certifi


SNAPSHOT_HEIGHT = 4_595_000
ASSET = "Electrum-LCC-Windows-x64.exe"
TLS = ssl.create_default_context(cafile=certifi.where())


def fetch(url):
    return urlopen(Request(url, headers={"User-Agent": "Electrum-LCC-release-test"}), timeout=90, context=TLS)


def download_release(directory):
    tag = os.environ["GITHUB_REF_NAME"]
    repo = os.environ["GITHUB_REPOSITORY"]
    with fetch(f"https://api.github.com/repos/{repo}/releases/tags/{tag}") as response:
        release = json.load(response)
    if release["tag_name"] != tag or release["draft"] or release["prerelease"] != ("-" in tag):
        raise ValueError("Expected the public release matching the requested tag and channel")
    asset, = release["assets"]
    if asset["name"] != ASSET:
        raise ValueError("Expected one Windows executable")
    path = directory / ASSET
    digest = hashlib.sha256()
    with fetch(asset["browser_download_url"]) as response, path.open("xb") as file:
        while chunk := response.read(1024 * 1024):
            file.write(chunk)
            digest.update(chunk)
    if asset["digest"] != "sha256:" + digest.hexdigest() or path.stat().st_size != asset["size"]:
        raise ValueError("Release executable differs from GitHub digest or size")
    print(f"Downloaded {asset['browser_download_url']} anonymously; SHA-256 {digest.hexdigest()}", flush=True)
    return path


def remote_tip():
    host = "electrumx.litecoincash.com.br"
    with socket.create_connection((host, 50002), timeout=15) as tcp:
        with TLS.wrap_socket(tcp, server_hostname=host) as sock, sock.makefile("rwb") as stream:
            for i, (method, params) in enumerate((
                ("server.version", ["Electrum-LCC release test", ["1.4", "1.6"]]),
                ("blockchain.headers.subscribe", []),
            )):
                stream.write((json.dumps(dict(id=i, method=method, params=params)) + "\n").encode())
                stream.flush()
                reply = json.loads(stream.readline())["result"]
    return reply["height"], bytes.fromhex(reply["hex"])


def test_launch(exe, env, profile, *, restart):
    # Each launch gets a new logfile. Wait for a new ElectrumX connection on restart.
    logs = profile / "logs"
    previous_logs = set(logs.glob("*"))
    headers = profile / "blockchain_headers"
    started = time.monotonic()
    height, expected = remote_tip()
    next_report = started + 30
    print(f"Starting GUI with no arguments, target block {height}, restart={restart}", flush=True)
    proc = subprocess.Popen([str(exe)], cwd=exe.parent, env=env)
    try:
        while time.monotonic() - started < 3600:
            if proc.poll() is not None:
                raise RuntimeError(f"GUI exited with status {proc.returncode}")
            if time.monotonic() >= next_report:
                snapshots = list(profile.glob("lcc-headers-*/snapshot.zip"))
                downloaded = sum(path.stat().st_size for path in snapshots if path.exists())
                local_height = headers.stat().st_size // 80 - 1 if headers.exists() else -1
                print(f"Snapshot bytes {downloaded}, local height {local_height}", flush=True)
                next_report = time.monotonic() + 60
            if headers.exists():
                with headers.open("rb") as f:
                    f.seek(height * 80)
                    block = f.read(80)
                if block:
                    if block != expected:
                        raise ValueError(f"Header mismatch at {height}")
                    fresh_logs = set(logs.glob("*")) - previous_logs
                    if any("connection established" in log.read_text(encoding="utf-8", errors="replace")
                           for log in fresh_logs):
                        latest, raw = remote_tip()
                        if latest != height or raw != expected:
                            height, expected = latest, raw
                            continue
                        identifier = hashlib.sha256(hashlib.sha256(block).digest()).digest()[::-1].hex()
                        print(f"Matched live tip {height}: {identifier}; {time.monotonic()-started:.1f} s", flush=True)
                        return
            time.sleep(2)
        raise RuntimeError("Timed out waiting for the published wallet to match ElectrumX")
    finally:
        if proc.poll() is None:
            # Only the one-file bootloader and child started by this test, in its disposable profile.
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], check=True, capture_output=True)
            proc.wait(timeout=30)


def main():
    with TemporaryDirectory(prefix="electrum-lcc-public-") as temp:
        directory = Path(temp)
        exe = download_release(directory)
        appdata = directory / "AppData"
        profile = appdata / "Electrum-LCC-Preview"
        wallets = profile / "wallets"
        wallets.mkdir(parents=True)
        # Model completed onboarding using one synthetic watch-only address, without keys or server caches.
        (wallets / "default_wallet").write_text(json.dumps({
            "wallet_type": "imported", "seed_version": 74,
            "genesis_blockhash": "12a765e31ffd4059bada1e25190f6e98c99d9714d334efa41a195a7e7e04bfe2",
            "addresses": {"CfLxARSeKe7gnBwfi93cJsQ5HBswkiiAuy": {}}, "use_encryption": False,
        }), encoding="utf-8")
        (profile / "config").write_text(json.dumps({
            "auto_connect": True, "terms_of_use_accepted": 2, "log_to_file": True,
        }), encoding="utf-8")
        env = dict(os.environ, APPDATA=str(appdata), QT_QPA_PLATFORM="offscreen")
        env.pop("ELECTRUMLCC_DIR", None)
        if (profile / "blockchain_headers").exists():
            raise RuntimeError("Test requires a profile without headers")
        for restart in (False, True):
            test_launch(exe, env, profile, restart=restart)
        message = f"Installed LCC mainnet snapshot at height {SNAPSHOT_HEIGHT}"
        installs = sum(log.read_text(encoding="utf-8", errors="replace").count(message)
                       for log in (profile / "logs").glob("*"))
        if installs != 1:
            raise RuntimeError(f"Expected exactly one authenticated snapshot install, found {installs}")
        print("Verified first sync and restart with one snapshot download.", flush=True)


if __name__ == "__main__":
    main()
