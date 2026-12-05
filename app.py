cat > ~/dirb-setup.sh << 'SHEOF'
#!/usr/bin/env bash
set -e
trap 'echo; echo "[!] Setup failed at line $LINENO. Fix the error above and re-run: bash ~/dirb-setup.sh"' ERR

mkdir -p ~/dirb-scout && cd ~/dirb-scout

# --- system packages (dirb + venv support) ---
sudo apt-get install -y dirb python3-venv python3-pip

# --- virtual environment (rebuild if broken/incomplete) ---
if [ ! -x venv/bin/pip ]; then
    rm -rf venv
    python3 -m venv venv
fi
./venv/bin/pip install -q --upgrade pip streamlit pandas

# --- backend: dirbtool.py ---
cat > dirbtool.py << 'PYEOF'
import os
import re
import shutil
import subprocess
import threading
from datetime import datetime
from urllib.parse import urlparse

import pandas as pd

OUTPUT_DIR = "dirb_reports"
os.makedirs(OUTPUT_DIR, exist_ok=True)

FILE_RE = re.compile(r"^\+ (https?://\S+) \(CODE:(\d+)\|SIZE:(\d+)\)", re.M)
DIR_RE = re.compile(r"^==> DIRECTORY: (https?://\S+)", re.M)


def validate_target(url):
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Only HTTP and HTTPS URLs are allowed.")
    if not parsed.hostname:
        raise ValueError("Invalid target URL.")
    return url.strip()


def make_stem(target):
    host = urlparse(target).hostname or "target"
    host = re.sub(r"[^A-Za-z0-9._-]", "_", host)
    return f"{host}_{datetime.now():%Y%m%d_%H%M%S}"


def run_dirb(target, wordlist, timeout=900, recursive=True, on_line=None):
    """Run dirb, streaming each output line to on_line(). Returns (output, path, timed_out)."""
    target = validate_target(target)
    if not os.path.isfile(wordlist):
        raise FileNotFoundError(f"Wordlist not found: {wordlist}")
    dirb_bin = shutil.which("dirb")
    if not dirb_bin:
        raise RuntimeError("DIRB is not installed (sudo apt install dirb).")

    cmd = [dirb_bin, target, wordlist, "-w", "-S"]  # -w ignore warnings, -S silent
    if not recursive:
        cmd.append("-r")

    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1, errors="ignore",
    )
    timed_out = threading.Event()

    def _kill():
        timed_out.set()
        proc.kill()

    timer = threading.Timer(timeout, _kill)
    timer.start()
    lines = []
    try:
        for line in proc.stdout:
            lines.append(line)
            if on_line:
                on_line(line)
        proc.wait()
    finally:
        timer.cancel()

    output = "".join(lines)
    if timed_out.is_set():
        output += f"\n[!] Scan timed out after {timeout}s (partial results).\n"

    path = os.path.join(OUTPUT_DIR, make_stem(target) + ".txt")
    with open(path, "w") as f:
        f.write(output)
    return output, path, timed_out.is_set()


def parse_results(output):
    dirs = {m.group(1).rstrip("/") for m in DIR_RE.finditer(output)}
    rows, seen = [], set()
    for m in FILE_RE.finditer(output):
        url = m.group(1)
        key = url.rstrip("/")
        if key in seen:
            continue
        seen.add(key)
        rows.append({
            "URL": url,
            "Type": "dir" if key in dirs else "file",
            "Status": int(m.group(2)),
            "Size": int(m.group(3)),
        })
    # directories announced by dirb but with no matching "+" line
    for d in sorted(dirs - seen):
        rows.append({"URL": d + "/", "Type": "dir", "Status": None, "Size": None})
    return pd.DataFrame(rows, columns=["URL", "Type", "Status", "Size"])


def scan_report(df):
    if df.empty:
        return {"total": 0, "found": 0, "forbidden": 0, "redirects": 0}
    return {
        "total": len(df),
        "found": int((df.Status == 200).sum()),
        "forbidden": int((df.Status == 403).sum()),
        "redirects": int(df.Status.isin([301, 302]).sum()),
    }


def save_csv(df, txt_path):
    path = os.path.splitext(txt_path)[0] + ".csv"
    df.to_csv(path, index=False)
    return path
PYEOF

# --- frontend: app.py ---
cat > app.py << 'PYEOF'
import streamlit as st
from dirbtool import run_dirb, parse_results, scan_report, save_csv

st.set_page_config(page_title="DIRB-SCOUT", page_icon="🛡️", layout="wide")
st.title("🛡️ DIRB-SCOUT")
st.caption("Web Directory Enumeration Dashboard")
st.warning("Only scan websites that you own or have explicit permission to test.")

target = st.text_input("Target Website", placeholder="http://127.0.0.1/")
wordlist = st.text_input("Wordlist Path", value="/usr/share/dirb/wordlists/common.txt")
c_a, c_b = st.columns(2)
timeout = c_a.number_input("Timeout (seconds)", 60, 7200, 900, step=60)
recursive = c_b.checkbox("Recursive scan (slower)", value=False)
authorized = st.checkbox("I have permission to scan this target.")

if st.button("START SCAN", type="primary"):
    if not authorized:
        st.error("Confirm authorization first.")
    elif not target:
        st.error("Enter a target URL.")
    else:
        try:
            live_box = st.empty()
            buf = []

            def on_line(line):
                buf.append(line.rstrip())
                live_box.code("\n".join(buf[-25:]), language=None)

            output, filepath, timed_out = run_dirb(
                target, wordlist, int(timeout), recursive, on_line
            )
            live_box.empty()
            df = parse_results(output)
            csv_path = save_csv(df, filepath)
            st.session_state["scan"] = {
                "output": output, "filepath": filepath, "csv_path": csv_path,
                "df": df, "report": scan_report(df), "timed_out": timed_out,
            }
        except Exception as e:
            st.session_state.pop("scan", None)
            st.error(str(e))

scan = st.session_state.get("scan")
if scan:
    if scan["timed_out"]:
        st.warning("Scan timed out - results are partial.")
    else:
        st.success(f"Scan completed! Saved to {scan['filepath']} and {scan['csv_path']}")
    r = scan["report"]
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Total Found", r["total"])
    c2.metric("HTTP 200", r["found"])
    c3.metric("HTTP 403", r["forbidden"])
    c4.metric("Redirects", r["redirects"])

    st.subheader("Directory Results")
    st.dataframe(scan["df"], use_container_width=True)

    d1, d2 = st.columns(2)
    d1.download_button("Download CSV Report", scan["df"].to_csv(index=False),
                       file_name="dirb_report.csv")
    d2.download_button("Download Full Output", scan["output"],
                       file_name="dirb_output.txt")
    with st.expander("Raw DIRB output"):
        st.code(scan["output"])
PYEOF

# --- launch ---
echo "[+] Starting DIRB-SCOUT at http://localhost:8501  (Ctrl+C to stop)"
./venv/bin/streamlit run app.py --server.address 127.0.0.1 --server.port 8501 --server.headless true
SHEOF
rm -rf ~/dirb-scout/venv
bash ~/dirb-setup.sh
