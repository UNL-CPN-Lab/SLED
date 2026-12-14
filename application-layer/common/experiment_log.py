# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
"""experiment_log.py — where the clients' results get written.

The three programs on the UE (camera, telemetry, iperf) measure; this file
records. Each of them hands its finished numbers to one of the functions
here and does no file writing of its own, so every result file and every
SUMMARY line come out of one place.

Files land in OUT_DIR (config.py). What each function writes:

    save_summary(name, summary)   the dict as indented JSON (rm_cam1.json,
                                  rm_tel.json, rm_ip_summary.json), AND the
                                  `SUMMARY {json}` line on stdout that
                                  ../postprocess_metrics.py parses
    save_csv(name, header, row_format, rows)
                                  the header line, then one line per row in
                                  the column formats the caller gives
    save_text(name, text)         written exactly as given (iperf3's own report)

None of these change the numbers they are given. The file names, header
lines and column formats are part of the contract: the results feed the
existing analysis scripts, so what lands on disk must stay the same.

stdlib only, Python 3.7+: this runs on the UE with no venv.
"""
import json
import os

import config


def path_for(name):
    """Where a result file goes: `name` inside OUT_DIR. A full path (the
    optional telemetry CSV is one) is used as it is. The directory is
    created if it is missing."""
    path = config.out(name)
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    return path


def save_summary(name, summary):
    """Write the summary dict as indented JSON, then print the one-line
    `SUMMARY {json}` form of it. Returns the path written.

    The SUMMARY line is the contract: the run scripts look for it and
    ../postprocess_metrics.py reads the keys. The keys come out in the
    dict's own order (no sort_keys), which is what the clients have always
    printed.
    """
    path = path_for(name)
    with open(path, "w") as handle:
        json.dump(summary, handle, indent=2)
    print("SUMMARY " + json.dumps(summary), flush=True)
    return path


def save_csv(name, header, row_format, rows):
    """Write a CSV: `header` as the first line, then `row_format` filled in
    once per row. Returns the path written.

    The caller says how each column is printed, so a value that must show
    two decimals shows two decimals whatever type it happens to arrive as.
    A row is either a dict, filled in by field name
    ("{image_id},{wall_ms:.2f}"), or a tuple, filled in by position
    ("{},{:.3f}").
    """
    path = path_for(name)
    with open(path, "w") as handle:
        handle.write(header + "\n")
        for row in rows:
            if isinstance(row, dict):
                handle.write(row_format.format(**row) + "\n")
            else:
                handle.write(row_format.format(*row) + "\n")
    return path


def save_text(name, text):
    """Write `text` exactly as given. For a file another program produced
    (iperf3's JSON report) that has to reach disk untouched. Returns the
    path written."""
    path = path_for(name)
    with open(path, "w") as handle:
        handle.write(text)
    return path
