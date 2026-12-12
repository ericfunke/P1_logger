import re, csv
from datetime import datetime

# first commit

CODES = {
    "timestamp":      "0-0:1.0.0",
    "current_L1_A":   "1-0:31.7.0",
    "current_L2_A":   "1-0:51.7.0",
    "current_L3_A":   "1-0:71.7.0",
    "power_L1_kW":    "1-0:21.7.0",
    "power_L2_kW":    "1-0:41.7.0",
    "power_L3_kW":    "1-0:61.7.0",
    "power_total_kW": "1-0:1.7.0",      # as reported by the meter
    "return_L1_kW":   "1-0:22.7.0",
    "return_L2_kW":   "1-0:42.7.0",
    "return_L3_kW":   "1-0:62.7.0",
    "return_total_kW":"1-0:2.7.0",
}

def get(t, code):
    m = re.search(re.escape(code) + r"\(([^)*]+)", t)
    return m.group(1) if m else ""

def f(x):
    return float(x) if x else 0.0

text = open("p1.txt", encoding="ascii", errors="ignore").read()

header = list(CODES) + ["power_sum_phases_kW", "net_power_kW"]
pattern = re.compile(r'^([^,\n]+),([^,\n]*),"(/.*?!)', re.S | re.M)

with open("p1.csv", "w", newline="") as out:
    w = csv.writer(out)
    w.writerow(["logged_utc", "log_status"] + header)
    for m in pattern.finditer(text):
        logged, status, t = m.groups()
        row = {k: get(t, c) for k, c in CODES.items()}

        ts = row["timestamp"]
        if ts:
            row["timestamp"] = datetime.strptime(ts[:12], "%y%m%d%H%M%S").isoformat(sep=" ")

        delivered = f(row["power_L1_kW"]) + f(row["power_L2_kW"]) + f(row["power_L3_kW"])
        returned  = f(row["return_L1_kW"]) + f(row["return_L2_kW"]) + f(row["return_L3_kW"])

        w.writerow([logged, status] + list(row.values()) + [round(delivered, 3), round(delivered - returned, 3)])
