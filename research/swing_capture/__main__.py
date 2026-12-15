"""python -m research.swing_capture [--store] [--setting A|B|C] [--since YYYY-MM-DD]"""
import argparse

import pandas as pd

from db.schema import get_connection
from research.swing_capture import live

ap = argparse.ArgumentParser(prog="python -m research.swing_capture")
ap.add_argument("--store", action="store_true")
ap.add_argument("--setting", default="B", choices=("A", "B", "C"))
ap.add_argument("--since", default=live.SINCE)
a = ap.parse_args()
conn = get_connection()
try:
    res = live.build(conn, a.setting, a.since)
    print(f"{res['since']} to {res['upto']}: {res['summary']['rule']}; top {res['top_n']}")
    print(pd.DataFrame(res["summary"]["funnel"]).to_string(index=False))
    if a.store:
        print("stored run", live.store(conn, res))
finally:
    conn.close()
