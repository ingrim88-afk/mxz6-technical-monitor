"""Read-only ISS transport and current MIX contract discovery.

Use the normal CA trust store first. If MOEX's Russian NCA chain is not
trusted, obtain the officially published root over verified HTTPS, verify its
pinned SHA-256 DER fingerprint, and scope the extra CA to ISS requests only.
Never disable certificate or hostname verification.
"""
from datetime import date
import hashlib
from pathlib import Path
import re
import ssl
import tempfile
from urllib.parse import urlsplit

import requests

ROOT_URL = "https://gu-st.ru/content/lending/russian_trusted_root_ca_pem.crt"
ROOT_SHA256 = "d26d2d0231b7c39f92cc738512ba54103519e4405d68b5bd703e9788ca8ecf31"
SECURITIES_URL = "https://iss.moex.com/iss/engines/futures/markets/forts/boards/RFUD/securities.json"


def verified_root(raw):
    pem = raw.decode("ascii").strip()
    if pem.count("-----BEGIN CERTIFICATE-----") != 1 or pem.count("-----END CERTIFICATE-----") != 1:
        raise ValueError("MOEX NCA: expected exactly one PEM root certificate")
    der = ssl.PEM_cert_to_DER_cert(pem)
    if hashlib.sha256(der).hexdigest() != ROOT_SHA256:
        raise ValueError("MOEX NCA: root SHA-256 fingerprint does not match; stop and verify official certificate")
    return pem.encode("ascii") + b"\n"


class MoexSession(requests.Session):
    def __init__(self):
        super().__init__()
        self._ca_dir = None
        self._ca_bundle = None

    def _prepare_ca(self):
        # The download itself must pass ordinary public CA verification.
        with requests.get(ROOT_URL, timeout=(10, 20), verify=True, allow_redirects=False) as response:
            if response.status_code != 200:
                raise RuntimeError(f"Official MOEX NCA root download: HTTP {response.status_code}")
            pem = verified_root(response.content)
        self._ca_dir = tempfile.TemporaryDirectory(prefix="moex-ca-")
        path = Path(self._ca_dir.name) / "bundle.pem"
        path.write_bytes(Path(requests.certs.where()).read_bytes() + b"\n" + pem)
        self._ca_bundle = str(path)

    def request(self, method, url, **kwargs):
        u = urlsplit(url)
        if u.scheme != "https" or u.hostname != "iss.moex.com" or u.port not in (None, 443):
            raise ValueError("MoexSession is restricted to HTTPS iss.moex.com")
        kwargs["verify"] = self._ca_bundle or True
        kwargs["allow_redirects"] = False
        try:
            response = super().request(method, url, **kwargs)
        except requests.exceptions.SSLError:
            if self._ca_bundle is not None:
                raise
            self._prepare_ca()
            kwargs["verify"] = self._ca_bundle
            response = super().request(method, url, **kwargs)
        if 300 <= response.status_code < 400:
            response.close()
            raise ValueError("Unexpected ISS redirect")
        return response

    def close(self):
        super().close()
        if self._ca_dir is not None:
            self._ca_dir.cleanup()
            self._ca_dir = None


def block_rows(obj, name):
    block = obj.get(name)
    if not isinstance(block, dict):
        raise ValueError(f"ISS metadata missing block {name}")
    columns = block.get("columns", [])
    data = block.get("data", [])
    return [dict(zip(columns, row)) for row in data]


def select_mix_contract(securities, marketdata, today, previous=None):
    """Select the unexpired quarterly MIX by highest OI; never roll backwards.

    Expiry day is conservatively excluded. Use previous-session OI if current
    OI is missing; fail closed if no positive liquid contract can be verified.
    """
    live_oi = {r.get("SECID"): r.get("OPENPOSITION") for r in marketdata}
    candidates = []
    for row in securities:
        ticker = str(row.get("SECID", ""))
        if not re.fullmatch(r"MX[HMUZ][0-9]{1,2}", ticker):
            continue
        if not str(row.get("SHORTNAME", "")).startswith("MIX-"):
            continue
        try:
            expiry = date.fromisoformat(str(row["LASTTRADEDATE"])[:10])
            raw_oi = live_oi.get(ticker)
            oi = int(raw_oi if raw_oi is not None else row.get("PREVOPENPOSITION") or 0)
        except (KeyError, ValueError, TypeError):
            continue
        if expiry <= today:
            continue
        candidates.append((expiry, oi, ticker, row))
    # Do not revert to an earlier expiry if current OI briefly oscillates.
    prior = next((x[0] for x in candidates if x[2] == previous), None)
    if prior is not None:
        candidates = [x for x in candidates if x[0] >= prior]
    liquid = [x for x in candidates if x[1] > 0]
    if not liquid:
        raise ValueError("ISS has no verified liquid, unexpired MIX quarterly contract")
    expiry, oi, ticker, row = min(liquid, key=lambda x: (-x[1], x[0], x[2]))
    # Existing Stage A is explicitly calibrated to 25 points = 25 RUB.
    if float(row.get("MINSTEP") or 0) != 25 or float(row.get("STEPPRICE") or 0) != 25:
        raise ValueError(f"{ticker}: contract tick/ruble multiplier differs from Stage A; manual review required")
    return ticker


def resolve_mix_contract(now, previous=None):
    with MoexSession() as session:
        response = session.get(SECURITIES_URL, params={
            "iss.meta": "off", "iss.only": "securities,marketdata",
            "securities.columns": "SECID,SHORTNAME,LASTTRADEDATE,PREVOPENPOSITION,MINSTEP,STEPPRICE",
            "marketdata.columns": "SECID,OPENPOSITION",
        }, timeout=25)
        response.raise_for_status()
        obj = response.json()
    return select_mix_contract(block_rows(obj, "securities"), block_rows(obj, "marketdata"),
                               now.date(), previous)
