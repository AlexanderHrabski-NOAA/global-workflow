#!/usr/bin/env python3
"""
Compare two COMROOT/pslot directory trees (e.g. test runs _t1 and _t2).
The top-level logs/ directory is ignored.
With -c YYYYMMDDHH, only that cycle is compared (files under
<run>.YYYYMMDD/HH/); otherwise all cycles are.

Step 1: report files that exist in only one of the trees.
Step 2: for files present in both, compare SHA-256 checksums and report
        any that differ (i.e. are NOT bit-for-bit identical).
Then a SUMMARY: files in only one tree, and files whose checksums differ,
grouped by type (NetCDF, GRIB2, CSV, Other).
Step 3: DETAILED ANALYSIS, each differing file under its own banner:
        *.nc            whether nccmp.sh returned 0, plus the `ncdump -h` header diff (headers are compared
                        right after the checksums and reported in the SUMMARY)
        *.grb2          g2cmp.sh exit status (note: 1 means identical, see check_g2cmp)
        *.csv           a unified diff
Finally, a FOLLOW-UP section with a ready-to-run nccmp.sh / g2cmp.sh command for
each file those scripts flagged. Diffs are colored (red = removed, green = added)
when writing to a terminal.
Files ending in .txt, .log, .tar, .tar.gz or .tgz are ignored entirely.

Usage:
    compare_comroot.py [-c YYYYMMDDHH] /path/to/COMROOT/pslot_1 /path/to/COMROOT/pslot_2

Requires Python 3.11+ (hashlib.file_digest).
Exit status: 0 if the trees are identical, 1 otherwise.
"""

import argparse
import difflib
import hashlib
import os
import shlex
import subprocess
import sys

# The content-aware comparison scripts live next to this one.
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# File extension -> script used to look closer at files whose checksums differ.
NETCDF_EXTENSIONS = (".nc", ".nc4")
GRIB2_EXTENSIONS = (".grb2", ".grib2")
CSV_EXTENSIONS = (".csv",)
IGNORED_EXTENSIONS = (".txt", ".log", ".tar", ".tar.gz", ".tgz")  # not compared at all


# ANSI colors, used only when writing to a terminal.
USE_COLOR = sys.stdout.isatty()
RED, GREEN, CYAN, BOLD = "31", "32", "36", "1"


def color(text, code):
    return f"\033[{code}m{text}\033[0m" if USE_COLOR else text


def print_indented(text, is_diff=False):
    """Print text indented under its file, or '(no output)' if empty.

    With is_diff, color removed lines red, added lines green, and hunk headers cyan.
    """
    text = text.strip("\n")
    if not text:
        print("    (no output)")
        return
    for line in text.splitlines():
        if is_diff and line.startswith(("---", "+++")):
            line = color(line, BOLD)
        elif is_diff and line.startswith("-"):
            line = color(line, RED)
        elif is_diff and line.startswith("+"):
            line = color(line, GREEN)
        elif is_diff and line.startswith("@@"):
            line = color(line, CYAN)
        print("    " + line)


def print_subheader(title):
    print("  " + color(f"--- {title} ---", CYAN))


def run_quiet(script, path1, path2):
    """Run one of the comparison scripts in this directory, discarding its
    output, and return its exit status."""
    result = subprocess.run([os.path.join(SCRIPT_DIR, script), path1, path2],
                            capture_output=True, text=True)
    return result.returncode


def check_nccmp(path1, path2):
    """nccmp.sh returns 0 when the data values are identical.

    Returns True if the file needs follow-up (nccmp returned nonzero).
    """
    code = run_quiet("nccmp.sh", path1, path2)
    print_subheader("nccmp.sh")
    if code == 0:
        print("    nccmp.sh returned 0: data values are IDENTICAL")
        return False
    print(color(f"    nccmp.sh returned {code} (NONZERO): "
                "data values DIFFER or nccmp failed", RED))
    return True


def check_g2cmp(path1, path2):
    """g2cmp.sh ends in `grep -v`, which inverts the usual meaning of its exit status:
        1  grep kept no lines: no record had a correlation other than 1 (IDENTICAL)
        0  grep kept lines:    at least one record differs
        2+ grep (or the shell) failed
    Note the pipeline's status is grep's, so a wgrib2 failure is not visible here.

    Returns True if the file needs follow-up (anything but status 1).
    """
    code = run_quiet("g2cmp.sh", path1, path2)
    print_subheader("g2cmp.sh")
    if code == 1:
        print("    g2cmp.sh returned 1: no records with correlation != 1 (IDENTICAL)")
        return False
    meaning = "some records DIFFER" if code == 0 else "g2cmp.sh failed"
    print(color(f"    g2cmp.sh returned {code} (NONZERO is NOT the failure signal here; "
                f"0 means records were flagged): {meaning}", RED))
    return True


def unified_diff(lines1, lines2, path1, path2):
    """Return a unified diff of two lists of lines as text ('' if identical)."""
    return "".join(difflib.unified_diff(lines1, lines2, fromfile=path1, tofile=path2))


def compare_headers(path1, path2):
    """Compare the `ncdump -h` headers (dimensions, variables, attributes).

    Returns (status, text), where status is one of:
        "differ"       text is a unified diff of the two headers
        "identical"    text is empty
        "unavailable"  ncdump is not on PATH, or failed; text says why
    """
    headers = []
    for path in (path1, path2):
        try:
            result = subprocess.run(["ncdump", "-h", path], capture_output=True, text=True)
        except FileNotFoundError:
            return "unavailable", "ncdump not found on PATH (load a netcdf module)"
        if result.returncode != 0:
            return "unavailable", f"ncdump -h failed on {path}: {result.stderr.strip()}"
        headers.append(result.stdout.splitlines(keepends=True))
    diff = unified_diff(headers[0], headers[1], path1, path2)
    return ("differ", diff) if diff else ("identical", "")


def print_header_result(header_result):
    """Print a stored header comparison in the detailed analysis."""
    status, text = header_result
    print_subheader("ncdump -h diff")
    if status == "differ":
        print_indented(text, is_diff=True)
    elif status == "identical":
        print_indented("headers are identical")
    else:
        print_indented(text)


def diff_text(path1, path2):
    """Print a unified diff of two text files."""
    contents = []
    for path in (path1, path2):
        with open(path, errors="replace") as f:
            contents.append(f.readlines())
    print_subheader("text diff")
    print_indented(unified_diff(contents[0], contents[1], path1, path2), is_diff=True)


def category(rel):
    """Classify a file by extension: NetCDF, GRIB2, CSV, or Other."""
    if rel.endswith(NETCDF_EXTENSIONS):
        return "NetCDF"
    if rel.endswith(GRIB2_EXTENSIONS):
        return "GRIB2"
    if rel.endswith(CSV_EXTENSIONS):
        return "CSV"
    return "Other"


def deeper_compare(path1, path2, rel, header_result=None):
    """For a file with differing checksums, look closer based on its category:
        NetCDF   nccmp.sh exit status, plus the stored `ncdump -h` header diff
        GRIB2    g2cmp.sh exit status
        CSV      a unified text diff
    Other files get no extra check.

    Returns the name of the script to follow up with ("nccmp.sh" or "g2cmp.sh")
    if it flagged the file, else None.
    """
    kind = category(rel)
    if kind == "NetCDF":
        flagged = check_nccmp(path1, path2)
        print_header_result(header_result)
        return "nccmp.sh" if flagged else None
    if kind == "GRIB2":
        return "g2cmp.sh" if check_g2cmp(path1, path2) else None
    if kind == "CSV":
        diff_text(path1, path2)
    return None


HEADER_LABELS = {"differ": "headers DIFFER",
                 "identical": "headers identical",
                 "unavailable": "headers not compared"}


def print_banner(text):
    """Print a prominent banner so each file's diffs are easy to tell apart."""
    print()
    print(color("=" * 78, BOLD))
    print(color(text, BOLD))
    print(color("=" * 78, BOLD))


def print_summary(only_in_1, only_in_2, mismatched, errors, header_results):
    """Final recap: missing files, then checksum mismatches grouped by category."""
    print_banner("SUMMARY")
    print(f"Files only in tree 1: {len(only_in_1)}")
    for f in only_in_1:
        print(f"  {f}")
    print(f"Files only in tree 2: {len(only_in_2)}")
    for f in only_in_2:
        print(f"  {f}")
    print(f"Files with different checksums: {len(mismatched)}")
    for kind in ("NetCDF", "GRIB2", "CSV", "Other"):
        group = [f for f in mismatched if category(f) == kind]
        if group:
            print(f"  {kind} ({len(group)}):")
            for f in group:
                if kind == "NetCDF":
                    print(f"    {f}  [{HEADER_LABELS[header_results[f][0]]}]")
                else:
                    print(f"    {f}")
    if errors:
        print(f"Files that could not be read: {len(errors)}")
        for f, e in errors:
            print(f"  {f}: {e}")
    print()


def print_followups(followups):
    """List a ready-to-run command for each file a comparison script flagged."""
    print_banner("FOLLOW-UP")
    if not followups:
        print("No files were flagged by nccmp.sh or g2cmp.sh.")
        print()
        return
    print(color(f"Files flagged by nccmp.sh / g2cmp.sh: {len(followups)}", RED))
    print("  Explore any of them with:")
    for script, path1, path2 in followups:
        print(f"    {shlex.quote(os.path.join(SCRIPT_DIR, script))} "
              f"{shlex.quote(path1)} {shlex.quote(path2)}")
    print()


def in_cycle(rel_path, cycle):
    """True if a path (relative to COMROOT/pslot) belongs to the given cycle.

    Cycle data lives under <run>.YYYYMMDD/HH/...
    e.g. gfs.20210323/18/model/...
    Anything else (e.g. top-level files) belongs to no cycle.
    """
    parts = rel_path.split(os.sep)
    date, hour = cycle[:8], cycle[8:]
    return len(parts) >= 2 and parts[0].endswith("." + date) and parts[1] == hour


def list_files(root, cycle=None):
    """Return the set of file paths under root, relative to root.

    If cycle (YYYYMMDDHH) is given, only files belonging to that cycle
    are included; otherwise all files are included.

    Symlinks are listed as files too (they are compared by what they
    point to when checksummed; broken links are reported as errors).
    """
    found = set()
    for dirpath, dirnames, filenames in os.walk(root):
        # Ignore the top-level logs/ directory (job logs differ run to run)
        if dirpath == root:
            dirnames[:] = [d for d in dirnames if d != "logs"]
        for name in filenames:
            if name.endswith(IGNORED_EXTENSIONS):
                continue
            full_path = os.path.join(dirpath, name)
            rel_path = os.path.relpath(full_path, root)
            if cycle is None or in_cycle(rel_path, cycle):
                found.add(rel_path)
    return found


def checksum(path):
    """Return the SHA-256 hex digest of a file's contents (needs Python 3.11+)."""
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("tree1", help="first COMROOT/pslot directory")
    parser.add_argument("tree2", help="second COMROOT/pslot directory")
    parser.add_argument("-c", "--cycle", metavar="YYYYMMDDHH",
                        help="only compare this cycle (default: all cycles)")
    args = parser.parse_args()

    for tree in (args.tree1, args.tree2):
        if not os.path.isdir(tree):
            sys.exit(f"ERROR: not a directory: {tree}")
    if args.cycle and not (len(args.cycle) == 10 and args.cycle.isdigit()):
        sys.exit(f"ERROR: cycle must be YYYYMMDDHH, got: {args.cycle}")

    files1 = list_files(args.tree1, args.cycle)
    files2 = list_files(args.tree2, args.cycle)

    # ---- Step 1: compare by file existence --------------------------------
    only_in_1 = sorted(files1 - files2)
    only_in_2 = sorted(files2 - files1)
    shared = sorted(files1 & files2)

    print(f"Tree 1: {args.tree1} ({len(files1)} files)")
    print(f"Tree 2: {args.tree2} ({len(files2)} files)")
    print()

    print(f"Files only in tree 1: {len(only_in_1)}")
    for f in only_in_1:
        print(f"  {f}")
    print(f"Files only in tree 2: {len(only_in_2)}")
    for f in only_in_2:
        print(f"  {f}")
    print()

    # ---- Step 2: compare checksums of shared files ------------------------
    mismatched = []
    errors = []
    for num,rel in enumerate(shared):
        print(f"Comparing checksums for {rel}... ({num+1}/{len(shared)})")
        try:
            if checksum(os.path.join(args.tree1, rel)) != checksum(os.path.join(args.tree2, rel)):
                mismatched.append(rel)
        except OSError as e:  # e.g. broken symlink, permission denied
            errors.append((rel, e))

    print()
    print(f"Shared files: {len(shared)}")
    print(f"Shared files with DIFFERENT checksums: {len(mismatched)}")

    # ---- Compare headers of NetCDF files with differing checksums ----------
    # Stored now so the summary can report them and the analysis can show the diffs.
    header_results = {}
    netcdf_mismatched = [rel for rel in mismatched if category(rel) == "NetCDF"]
    for num, rel in enumerate(netcdf_mismatched, start=1):
        print(f"Comparing headers for {rel}... ({num}/{len(netcdf_mismatched)})")
        header_results[rel] = compare_headers(os.path.abspath(os.path.join(args.tree1, rel)),
                                              os.path.abspath(os.path.join(args.tree2, rel)))

    # ---- Summary first, then the detailed analysis ------------------------
    print_summary(only_in_1, only_in_2, mismatched, errors, header_results)

    # ---- Step 3: look closer at each file that differs --------------------
    # Informational only: the checksum mismatch already counts as a difference.
    followups = []  # (script, path1, path2) for files flagged by nccmp.sh / g2cmp.sh
    if mismatched:
        print_banner("DETAILED ANALYSIS")
    for num, rel in enumerate(mismatched, start=1):
        print_banner(f"[{num}/{len(mismatched)}] {category(rel)}: {rel}")
        path1 = os.path.abspath(os.path.join(args.tree1, rel))
        path2 = os.path.abspath(os.path.join(args.tree2, rel))
        flagged_by = deeper_compare(path1, path2, rel, header_results.get(rel))
        if flagged_by:
            followups.append((flagged_by, path1, path2))
    print_followups(followups)

    # ---- Verdict ----------------------------------------------------------
    identical = not (only_in_1 or only_in_2 or mismatched or errors)
    print("RESULT: trees are bit-for-bit IDENTICAL" if identical
          else "RESULT: trees DIFFER")
    return 0 if identical else 1


if __name__ == "__main__":
    sys.exit(main())
