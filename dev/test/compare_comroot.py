#!/usr/bin/env python3
"""
Compare two COMROOT/pslot directory trees (e.g. test runs _t1 and _t2)
to check that their output is bit-for-bit identical.

What is compared:
    Every file under each pslot, EXCEPT the top-level logs/ directory and
    files ending in .txt or .log. (Archives and compressed files are compared.)
    With -c YYYYMMDDHH, only that cycle (files under <run>.YYYYMMDD/HH/).
    Symlinks to files and directories are followed.

How:
    1. File existence: list files present in only one of the trees.
    2. Content: for every file present in both trees, first compare file sizes
       (different sizes mean different content, so no checksum is needed), then
       compare SHA-256 checksums. THE COMPARISON LOGIC IS ALL IN compare_file() BELOW.
    3. Diffs, for files that differ:
           NetCDF (.nc, .nc4)   diff of the `ncdump -h` headers, and a comparison of
                                every variable's values (number of differing values and
                                the largest absolute difference); skip the latter with
                                --skip-netcdf-data
           GRIB2 file           comparison of the values of every record, using wgrib2
                                (number of differing values and the largest absolute
                                difference); skip it with --skip-grib2-data. A GRIB2 file
                                is recognized by its content ("GRIB" ... edition 2).
           any text file        diff of the contents (text = valid UTF-8, no NUL bytes;
                                judged by content, not by extension)
       Other binary files are listed but not examined further.
    Steps 2 and 3 run in parallel, one task per file, in -j/--jobs worker processes.

Output:
    Progress messages go to stdout only.
    Logs are written under <global-workflow root>/logs/comroot-compare/<pslot_1>_vs_<pslot_2>/:
        summary.log     overview, then per cycle: file existence and the list of
                        differing files (no diffs). Also printed to stdout.
        <cycle>.diff    one per cycle: that cycle's summary, the number of differing
                        files, which file types are diffable and how many files are,
                        then the diffs. Files not inside any cycle directory go in
                        no_cycle.diff. Within a cycle, differing files and diffs are
                        grouped by file extension.
    The logs are the same no matter how many jobs are used.
    Logs of an earlier run in the same directory are removed first.

Usage:
    compare_comroot.py [-c YYYYMMDDHH] [-j JOBS] [--skip-netcdf-data] [--skip-grib2-data] [--wgrib2-threads N] /path/to/COMROOT/pslot_1 /path/to/COMROOT/pslot_2

Requires Python 3.11+ (hashlib.file_digest). The NetCDF header diff needs `ncdump` on the PATH and
the NetCDF value comparison needs the netCDF4 Python module; the GRIB2 comparison needs wgrib2
($WGRIB2 if set, else wgrib2 on the PATH) and numpy. Without them those comparisons are reported
as "not compared" and everything else still works. Each wgrib2 process is limited to one thread
(--wgrib2-threads): the files are already compared in parallel (-j), and wgrib2's default of one thread
per CPU, times many processes at once, overloads the machine.
Exit status: 0 if the trees are identical, 1 otherwise. Having no files to compare, a directory
that cannot be listed, or a symlink loop is an error (1).
"""

import argparse
import codecs
import difflib
import hashlib
import itertools
import math
import multiprocessing
import os
import struct
import subprocess
import sys
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field

NETCDF_EXTENSIONS = (".nc", ".nc4")

# Not compared at all
IGNORED_EXTENSIONS = (".txt", ".log")
IGNORED_TOP_LEVEL_DIRS = ("logs",)

# Text files larger than this are not diffed (the diff is held in memory)
MAX_TEXT_DIFF_BYTES = 20 * 1024 * 1024

# NetCDF variables are read in pieces of at most this many bytes per file, or of one disk chunk if that
# is bigger (a chunk is decompressed whole however little of it is read), and the pieces are compared
# this many values at a time.
NETCDF_CHUNK_BYTES = 32 * 1024 * 1024
COMPARE_BLOCK_VALUES = 512 * 1024

# The most differing variables or records listed in a value comparison; the rest are counted.
MAX_DETAIL_LINES = 20

# How the worker processes are started: "spawn" gives each a clean start, sharing no library state
# (the unit tests use "fork", which is much faster when the main program is pytest)
MULTIPROCESSING_START_METHOD = "spawn"

# wgrib2 writes this value (9.999e20) for points that are undefined (masked by a bitmap)
GRIB2_UNDEFINED_LIMIT = 9.9e20

# Label for files that are not inside any <run>.YYYYMMDD/HH/ directory
NO_CYCLE = "no cycle"


def find_gw_root():
    """The global-workflow root: $HOMEglobal if set, else git rev-parse from this script's directory
    (the same approach as dev/ush/gw_setup.sh and load_modules.sh)."""
    if os.environ.get("HOMEglobal"):
        return os.environ["HOMEglobal"]
    script_dir = os.path.dirname(os.path.realpath(__file__))
    try:
        return subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=script_dir,
                              capture_output=True, text=True, check=True).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        sys.exit("ERROR: unable to determine the global-workflow root: set HOMEglobal "
                 "or run from a git checkout")


# =============================================================================
# THE CORE: compare one file that exists in both trees
# =============================================================================

def checksum(path):
    """Return the SHA-256 hex digest of a file's contents (needs Python 3.11+)."""
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


@dataclass
class FileResult:
    rel_path: str
    outcome: str        # "identical", "differ", or "unreadable"
    reason: str = ""    # for "differ": "size" or "checksum"
    detail: tuple = None  # (status, text) from compare_headers/compare_text, if any
    data_detail: tuple = None  # (status, text) from compare_data, for NetCDF files, if requested
    grib2: bool = False   # detail is a GRIB2 record comparison (compare_grib2)
    error: str = ""     # for "unreadable"


def compare_file(rel_path, tree1, tree2, netcdf_data=True, grib2_data=True, grib2_threads=1):
    """Compare one file present in both trees. Runs in a worker process.

    1. If the file sizes differ, the files differ (no checksum needed).
    2. Otherwise the files are "identical" only if their SHA-256 checksums are equal.
    If the files differ, NetCDF files get a header diff and (if netcdf_data is true) a
    comparison of their variables' values, GRIB2 files get (if grib2_data is true) a
    comparison of their records' values (with each wgrib2 process limited to grib2_threads
    threads), and text files get a text diff.
    An OSError (broken symlink, permission denied, ...) makes the file "unreadable",
    which counts as a difference. Any other exception is deliberately NOT caught:
    it stops the whole run, because a validation tool must never skip a file silently.
    """
    path1 = os.path.abspath(os.path.join(tree1, rel_path))
    path2 = os.path.abspath(os.path.join(tree2, rel_path))

    try:
        if os.path.getsize(path1) != os.path.getsize(path2):
            reason = "size"
        elif checksum(path1) != checksum(path2):
            reason = "checksum"
        else:
            return FileResult(rel_path, "identical")
    except OSError as error:
        return FileResult(rel_path, "unreadable", error=str(error))

    detail = data_detail = None
    grib2 = False
    if is_netcdf(rel_path):
        detail = compare_headers(path1, path2)
        if netcdf_data:
            data_detail = compare_data(path1, path2)
    elif is_grib2(path1) and is_grib2(path2):
        if grib2_data:
            detail = compare_grib2(path1, path2, grib2_threads)
            grib2 = True
    elif is_text(path1) and is_text(path2):
        detail = compare_text(path1, path2)
    return FileResult(rel_path, "differ", reason, detail, data_detail, grib2)


# =============================================================================
# Detail comparisons, for files that differ
# =============================================================================

def unified_diff(lines1, lines2, path1, path2):
    """Return a unified diff of two lists of lines (without line endings) as text.

    Returns '' if the lists are identical.
    """
    return "\n".join(difflib.unified_diff(lines1, lines2, fromfile=path1, tofile=path2,
                                          lineterm=""))


# Each detail comparison returns (status, text), where status is one of:
#     "differ"       text is a unified diff
#     "identical"    text is empty
#     "unavailable"  the comparison could not be done; text says why

def compare_headers(path1, path2):
    """Compare the `ncdump -h` headers (dimensions, variables, attributes) of two NetCDF files."""
    headers = []
    for path in (path1, path2):
        try:
            result = subprocess.run(["ncdump", "-h", path], capture_output=True, text=True, errors="backslashreplace")
        except FileNotFoundError:
            return "unavailable", "ncdump not found on PATH (load a netcdf module)"
        if result.returncode != 0:
            return "unavailable", f"ncdump -h failed on {path}: {result.stderr.strip()}"
        headers.append(result.stdout.splitlines())
    diff = unified_diff(headers[0], headers[1], path1, path2)
    return ("differ", diff) if diff else ("identical", "")


def netcdf_variables(group, prefix=""):
    """Return {path: variable} for every variable in a NetCDF group and its subgroups."""
    found = {prefix + name: var for name, var in group.variables.items()}
    for name, subgroup in group.groups.items():
        found.update(netcdf_variables(subgroup, f"{prefix}{name}/"))
    return found


def chunk_indices(shape, itemsize, disk_chunk=0):
    """Indices that cover a variable of this shape in pieces of at most NETCDF_CHUNK_BYTES,
    or of at most disk_chunk bytes if that is more.

    The pieces are slices along the first dimension whose steps are small enough, taken one
    index at a time of the dimensions before it; a scalar is a single piece.
    """
    if not shape:
        yield Ellipsis
        return
    limit = max(NETCDF_CHUNK_BYTES, disk_chunk)
    axis = 0
    while axis < len(shape) - 1 and itemsize * math.prod(shape[axis + 1:]) > limit:
        axis += 1
    step = max(1, limit // max(itemsize * math.prod(shape[axis + 1:]), 1))
    for outer in itertools.product(*(range(n) for n in shape[:axis])):
        for start in range(0, shape[axis], step):
            yield (*outer, slice(start, min(start + step, shape[axis])))


def disk_chunk_bytes(var):
    """The uncompressed size of one of a variable's chunks on disk, or 0 if it is not chunked."""
    chunks = var.chunking()  # a list of lengths, "contiguous", or None for netCDF3 files
    return math.prod(chunks) * var.dtype.itemsize if isinstance(chunks, list) else 0


def value_blocks(var1, var2, np):
    """The values of two variables of the same shape, as matching flat arrays of COMPARE_BLOCK_VALUES.

    Comparing needs temporary arrays several times the size of the data, hence the small blocks.
    """
    disk_chunk = max(disk_chunk_bytes(var1), disk_chunk_bytes(var2))
    for index in chunk_indices(var1.shape, var1.dtype.itemsize, disk_chunk):
        piece1 = np.asarray(var1[index]).ravel()
        piece2 = np.asarray(var2[index]).ravel()
        for start in range(0, piece1.size, COMPARE_BLOCK_VALUES):
            yield piece1[start:start + COMPARE_BLOCK_VALUES], piece2[start:start + COMPARE_BLOCK_VALUES]


def same_values(a, b, np):
    """Exact equality of non-numeric values, including variable-length arrays (NaN equals NaN)."""
    a, b = np.asarray(a), np.asarray(b)
    if a.dtype == object and b.dtype == object:  # variable-length: each element is an array or a string
        return all(same_values(x, y, np) for x, y in zip(a.flat, b.flat))
    if a.dtype.kind == "f" and b.dtype.kind == "f":
        return np.array_equal(a, b, equal_nan=True)
    return a.tolist() == b.tolist()


def compare_variable(name, var1, var2, np):
    """Compare the values of one NetCDF variable in two files.

    Returns a one-line description of how they differ, or None if all values are equal.
    Numbers are compared exactly (NaN equals NaN; -0.0 equals 0.0). Values are read in
    pieces so that large variables do not have to fit in memory.
    """
    label = f"{name}({', '.join(var1.dimensions)})"
    if var1.shape != var2.shape:
        return f"{label}: shape differs, {var1.shape} vs {var2.shape}"

    numeric = all(isinstance(v.datatype, np.dtype) and v.datatype.kind in "iuf" for v in (var1, var2))
    if not numeric:
        # strings, characters, compound and variable-length types: equal or not
        try:
            same = same_values(var1[...], var2[...], np)
        except ValueError:
            return f"{label}: values not compared (unsupported data type {var1.datatype})"
        return None if same else f"{label}: values differ"

    n_total = n_differ = n_nonfinite = 0
    largest = None
    for a, b in value_blocks(var1, var2, np):
        equal = a == b  # in the stored types, so large integers are not rounded
        if a.dtype.kind == "f" and b.dtype.kind == "f":
            equal |= np.isnan(a) & np.isnan(b)
        n_total += a.size
        unequal = ~equal
        count = int(unequal.sum())
        if count:
            n_differ += count
            with np.errstate(invalid="ignore"):
                difference = np.abs(a[unequal].astype(np.float64) - b[unequal].astype(np.float64))
            not_a_number = np.isnan(difference)  # one side NaN, or opposite infinities
            n_nonfinite += int(not_a_number.sum())
            if not not_a_number.all():
                # Magnitudes are computed in float64, so for integers beyond 2**53 a real difference can
                # round to 0; the count of differing values is still exact. Report only positive maxima.
                biggest = float(difference[~not_a_number].max())
                if biggest > 0:
                    largest = biggest if largest is None else max(largest, biggest)
    if not n_differ:
        return None
    text = f"{label}: {n_differ} of {n_total} values differ"
    if largest is not None:
        text += f", max abs difference {largest:.6g}"
    if n_nonfinite:
        text += f", {n_nonfinite} NaN/Inf mismatches"
    if var1.dtype != var2.dtype:
        text += f" [types differ: {var1.dtype} vs {var2.dtype}]"
    return text


def cap_lines(lines, hint):
    """The first MAX_DETAIL_LINES lines; if there are more, a line counting the rest and `hint`."""
    if len(lines) <= MAX_DETAIL_LINES:
        return lines
    return lines[:MAX_DETAIL_LINES] + [f"... and {len(lines) - MAX_DETAIL_LINES} additional; {hint}"]


def compare_data(path1, path2):
    """Compare the values of every variable in two NetCDF files (`ncdump -h` shows only the metadata).

    Returns (status, text) like the other detail comparisons: "differ" with one line per
    differing variable, "identical" if every value is equal (the files then differ only in
    how they are stored, e.g. compression, chunking, or the sign of a zero), or "unavailable".
    Attributes are not compared here; the header diff covers them.
    """
    try:
        import netCDF4
        import numpy
    except ImportError:
        return "unavailable", "the netCDF4 Python module was not found (pip install netCDF4)"

    netCDF4.set_chunk_cache(0)  # else every variable keeps up to 64 MB until its file is closed
    lines = []
    datasets = []
    try:
        for path in (path1, path2):
            datasets.append(netCDF4.Dataset(path, "r"))
            datasets[-1].set_auto_maskandscale(False)  # compare the stored values
        vars1, vars2 = (netcdf_variables(ds) for ds in datasets)
        lines += [f"{name}: only in file 1" for name in sorted(vars1.keys() - vars2.keys())]
        lines += [f"{name}: only in file 2" for name in sorted(vars2.keys() - vars1.keys())]
        for name in sorted(vars1.keys() & vars2.keys()):
            line = compare_variable(name, vars1[name], vars2[name], numpy)
            if line:
                lines.append(line)
        n_variables = len(vars1.keys() | vars2.keys())
    except (OSError, RuntimeError) as error:  # what netCDF4 raises for an unreadable file
        return "unavailable", f"could not read the NetCDF data: {error}"
    finally:
        for ds in datasets:
            ds.close()

    if not lines:
        return "identical", ""
    hint = "to see them all, use dev/test/nccmp.sh (nccmp) on the two files"
    return "differ", "\n".join([f"{len(lines)} of {n_variables} variables differ:"] + cap_lines(lines, hint))


class Grib2Unavailable(Exception):
    """The GRIB2 comparison could not be done; the message says why."""


def wgrib2_executable():
    return os.environ.get("WGRIB2") or "wgrib2"


def is_grib2(path):
    """True if the file starts like a GRIB edition 2 message: "GRIB", then the edition number 2 in byte 8."""
    with open(path, "rb") as f:
        start = f.read(8)
    return len(start) == 8 and start[:4] == b"GRIB" and start[7] == 2


def grib2_inventory(path, threads=1):
    """Return the descriptor of each record in a GRIB2 file, from `wgrib2 -s`.

    A descriptor is the inventory line without the record number and the byte offset
    (which depend on the sizes of the records before it), e.g.
    "d=2021122018:TMP:2 m above ground:anl:".
    """
    try:
        result = subprocess.run([wgrib2_executable(), path, "-ncpu", str(threads), "-s"], capture_output=True, text=True, errors="replace")
    except FileNotFoundError:
        raise Grib2Unavailable("wgrib2 not found (load the wgrib2 module or set $WGRIB2)")
    except OSError as error:
        raise Grib2Unavailable(f"could not run wgrib2: {error}")
    if result.returncode != 0:
        errors = [line.strip() for line in result.stderr.splitlines() if "ERROR" in line]
        raise Grib2Unavailable(f"wgrib2 failed on {path}: {errors[0] if errors else result.stderr.strip()[:200]}")
    descriptors = [fields[2] for fields in (line.split(":", 2) for line in result.stdout.splitlines()) if len(fields) == 3]
    if not descriptors:
        raise Grib2Unavailable(f"wgrib2 found no records in {path}")
    return descriptors


class Grib2Values:
    """The decoded values of a GRIB2 file's records, read in order from one wgrib2 process.

    wgrib2 writes each record as big-endian 32-bit floats between two 4-byte length markers
    (`-ieee`). Only one record is held in memory at a time, so files of any size can be
    compared. Points that are undefined are written as 9.999e20.
    """

    def __init__(self, path, numpy, threads=1):
        self.path = path
        self.numpy = numpy
        self.count = 0  # records read so far
        try:
            self.process = subprocess.Popen([wgrib2_executable(), path, "-ncpu", str(threads), "-inv", "/dev/null",
                                             "-ieee", "/dev/stdout"],
                                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except FileNotFoundError:
            raise Grib2Unavailable("wgrib2 not found (load the wgrib2 module or set $WGRIB2)")
        except OSError as error:
            raise Grib2Unavailable(f"could not run wgrib2: {error}")

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.process.stdout.close()
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()

    def read(self, index):
        """Return the values of record `index` (0-based), skipping the records before it.

        Records can only be read in order, so `index` must not be below one already read.
        """
        assert index >= self.count
        while True:
            values = self.read_next()
            self.count += 1
            if self.count - 1 == index:
                return values

    def read_next(self):
        stream = self.process.stdout
        head = stream.read(4)
        size = struct.unpack(">I", head)[0] if len(head) == 4 else None
        data = stream.read(size) if size is not None else b""
        tail = stream.read(4) if size is not None else b""
        if size is None or len(data) != size or len(tail) != 4:
            raise Grib2Unavailable(f"wgrib2 stopped early while decoding {self.path} (record {self.count + 1})")
        return self.numpy.frombuffer(data, dtype=">f4")


def compare_record(label, a, b, np):
    """Compare the values of one GRIB2 record in two files. None if equal, else a one-line description.

    Values are compared exactly (the decoded 32-bit floats). Points that are undefined in both
    files are equal; points undefined in only one are counted separately, not as a difference
    in value.
    """
    if a.size != b.size:
        return f"{label}: number of points differs, {a.size} vs {b.size}"
    undefined_a = a > GRIB2_UNDEFINED_LIMIT
    undefined_b = b > GRIB2_UNDEFINED_LIMIT
    unequal = ~((a == b) | (undefined_a & undefined_b) | (np.isnan(a) & np.isnan(b)))
    n_differ = int(unequal.sum())
    if not n_differ:
        return None
    defined_in_one = unequal & (undefined_a != undefined_b)
    both = unequal & ~defined_in_one
    with np.errstate(invalid="ignore"):
        difference = np.abs(a[both].astype(np.float64) - b[both].astype(np.float64))
    not_a_number = np.isnan(difference)  # one side NaN, or opposite infinities
    text = f"{label}: {n_differ} of {a.size} values differ"
    if not not_a_number.all():
        text += f", max abs difference {float(difference[~not_a_number].max()):.6g}"
    if defined_in_one.any():
        text += f", {int(defined_in_one.sum())} defined in only one file"
    if not_a_number.any():
        text += f", {int(not_a_number.sum())} NaN/Inf mismatches"
    return text


def compare_grib2(path1, path2, threads=1):
    """Compare the values of every record in two GRIB2 files, using wgrib2.

    Records are matched by their descriptor (date, variable, level, forecast time, ...), not
    by position, so a record that is added or removed does not hide differences in the others.
    Returns (status, text) like the other detail comparisons: "differ" with one line per
    difference, "identical" if all matched records have equal values and every record has a match
    (the files then differ only in how they are packed), or "unavailable".
    Each wgrib2 process uses `threads` OpenMP threads (-ncpu); without it wgrib2 uses every CPU.
    """
    try:
        import numpy
    except ImportError:
        return "unavailable", "numpy was not found (needed to compare GRIB2 values)"

    try:
        keys1, keys2 = grib2_inventory(path1, threads), grib2_inventory(path2, threads)
        matcher = difflib.SequenceMatcher(None, keys1, keys2, autojunk=False)
        pairs = [(a + k, b + k) for a, b, size in matcher.get_matching_blocks() for k in range(size)]
        matched1 = {i for i, _ in pairs}
        matched2 = {j for _, j in pairs}

        def label(i, j, key):
            return f"#{i + 1}" + ("" if i == j else f"/{j + 1}") + f" {key.strip(':')}"

        lines = [f"#{i + 1} {key.strip(':')}: only in file 1, or in another position" for i, key in enumerate(keys1)
                 if i not in matched1]
        lines += [f"#{j + 1} {key.strip(':')}: only in file 2, or in another position" for j, key in enumerate(keys2)
                  if j not in matched2]
        with Grib2Values(path1, numpy, threads) as values1, Grib2Values(path2, numpy, threads) as values2:
            for i, j in pairs:
                line = compare_record(label(i, j, keys1[i]), values1.read(i), values2.read(j), numpy)
                if line:
                    lines.append(line)
        n_records = len(pairs) + (len(keys1) - len(pairs)) + (len(keys2) - len(pairs))
    except Grib2Unavailable as error:
        return "unavailable", str(error)

    if not lines:
        return "identical", ""
    hint = "to see them all, use dev/test/g2cmp.sh (wgrib2) on the two files"
    return "differ", "\n".join([f"{len(lines)} of {n_records} records differ:"] + cap_lines(lines, hint))


def is_text(path):
    """True if the start of the file looks like UTF-8 text (no NUL bytes, valid UTF-8)."""
    with open(path, "rb") as f:
        start = f.read(8192)
    if b"\0" in start:
        return False
    try:
        # The incremental decoder tolerates a multi-byte character cut off at the end.
        codecs.getincrementaldecoder("utf-8")().decode(start, final=False)
    except UnicodeDecodeError:
        return False
    return True


def compare_text(path1, path2):
    """Compare the contents of two text files."""
    if max(os.path.getsize(path1), os.path.getsize(path2)) > MAX_TEXT_DIFF_BYTES:
        return "unavailable", f"text file larger than {MAX_TEXT_DIFF_BYTES // 2**20} MB; diff skipped"
    contents = []
    for path in (path1, path2):
        with open(path, errors="replace") as f:
            contents.append(f.read().splitlines())
    diff = unified_diff(contents[0], contents[1], path1, path2)
    return ("differ", diff) if diff else ("identical", "")


# =============================================================================
# Finding and classifying files
# =============================================================================

def cycle_of(rel_path):
    """Return the cycle (YYYYMMDDHH) a path belongs to, or NO_CYCLE.

    Cycle data lives under <run>.YYYYMMDD/HH/..., e.g. gdas.20211220/18/model/...
    """
    parts = rel_path.split(os.sep)
    if len(parts) >= 3:
        date = parts[0].rpartition(".")[2]
        hour = parts[1]
        if len(date) == 8 and date.isdigit() and len(hour) == 2 and hour.isdigit():
            return date + hour
    return NO_CYCLE


def list_files(root, cycle=None):
    """Return the set of file paths under root, relative to root, minus ignored ones.

    If cycle (YYYYMMDDHH) is given, only files belonging to that cycle are included.
    Symlinks are followed, both to files (checksummed by what they point to; broken
    links are reported as unreadable) and to directories. A directory that cannot be
    listed, or a link back to one of its own parents, stops the run.
    """
    def stop(error):
        sys.exit(f"ERROR: cannot list directory: {error}")

    found = set()
    parents = {root: {os.path.realpath(root)}}  # real paths of each directory and its parents
    for dirpath, dirnames, filenames in os.walk(root, onerror=stop, followlinks=True):
        if dirpath == root:
            dirnames[:] = [d for d in dirnames if d not in IGNORED_TOP_LEVEL_DIRS]
        seen = parents.pop(dirpath)
        for name in dirnames:
            path = os.path.join(dirpath, name)
            real = os.path.realpath(path)
            if real in seen:
                sys.exit(f"ERROR: symlink loop: {path}")
            parents[path] = seen | {real}
        for name in filenames:
            if name.endswith(IGNORED_EXTENSIONS):
                continue
            rel_path = os.path.relpath(os.path.join(dirpath, name), root)
            if cycle is None or cycle_of(rel_path) == cycle:
                found.add(rel_path)
    return found


def is_netcdf(rel_path):
    return rel_path.endswith(NETCDF_EXTENSIONS)


def extension_of(rel_path):
    """The file's extension (the part after the last dot), or "(none)"."""
    return os.path.splitext(rel_path)[1] or "(none)"


# =============================================================================
# Collecting results, per cycle
# =============================================================================

@dataclass
class CycleResult:
    only_in_1: list = field(default_factory=list)   # files missing from tree 2
    only_in_2: list = field(default_factory=list)   # files missing from tree 1
    n_shared: int = 0                               # files present in both trees
    mismatched: list = field(default_factory=list)  # shared files whose content differs
    reasons: dict = field(default_factory=dict)     # file -> "size" or "checksum"
    unreadable: list = field(default_factory=list)  # (file, error) for shared files
    details: dict = field(default_factory=dict)     # file -> (status, text): NetCDF headers or text diff
    data_details: dict = field(default_factory=dict)  # file -> (status, text): NetCDF variable values
    grib2: set = field(default_factory=set)         # files in `details` whose detail is a GRIB2 comparison

    def identical(self):
        return not (self.only_in_1 or self.only_in_2 or self.mismatched or self.unreadable)


def add_result(cycle_result, file_result):
    """Record one FileResult. Called from the main process only."""
    cycle_result.n_shared += 1
    if file_result.outcome == "differ":
        cycle_result.mismatched.append(file_result.rel_path)
        cycle_result.reasons[file_result.rel_path] = file_result.reason
        if file_result.detail:
            cycle_result.details[file_result.rel_path] = file_result.detail
        if file_result.data_detail:
            cycle_result.data_details[file_result.rel_path] = file_result.data_detail
        if file_result.grib2:
            cycle_result.grib2.add(file_result.rel_path)
    elif file_result.outcome == "unreadable":
        cycle_result.unreadable.append((file_result.rel_path, file_result.error))


def ordered_cycles(results):
    """Cycles in chronological order, with the NO_CYCLE section last."""
    cycles = sorted(c for c in results if c != NO_CYCLE)
    if NO_CYCLE in results:
        cycles.append(NO_CYCLE)
    return cycles


# =============================================================================
# The report: written to stdout (colored on a terminal) and to the log (plain)
# =============================================================================

RED, GREEN, CYAN, BOLD = "31", "32", "36", "1"  # ANSI color codes

HEADER_LABELS = {"differ": "headers DIFFER",
                 "identical": "headers identical",
                 "unavailable": "headers not compared"}

GRIB2_LABELS = {"differ": "records DIFFER",
                "identical": "records identical",
                "unavailable": "records not compared"}

DATA_LABELS = {"differ": "data DIFFER",
               "identical": "data identical",
               "unavailable": "data not compared"}


def status(message):
    """A progress message about the utility itself: stdout only, never logged."""
    print(message, flush=True)


class Report:
    """Writes every line to a log file (plain) and, if echo is set, to stdout (colored, if a terminal)."""

    def __init__(self, log_path, echo):
        self.log = open(log_path, "w")
        self.echo = echo
        self.use_color = sys.stdout.isatty()

    def line(self, text="", code=None):
        if self.echo:
            if code and self.use_color:
                print(f"\033[{code}m{text}\033[0m")
            else:
                print(text)
        self.log.write(text + "\n")

    def banner(self, text):
        self.line()
        self.line("=" * 78, BOLD)
        self.line(text, BOLD)
        self.line("=" * 78, BOLD)

    def subheader(self, title):
        self.line()
        self.line(f"  --- {title} ---", CYAN)

    def diff(self, text, indent):
        """Write a unified diff: removed lines red, added lines green, hunk headers cyan."""
        for line in text.splitlines():
            if line.startswith(("---", "+++")):
                code = BOLD
            elif line.startswith("-"):
                code = RED
            elif line.startswith("+"):
                code = GREEN
            elif line.startswith("@@"):
                code = CYAN
            else:
                code = None
            self.line(" " * indent + line, code)

    def close(self):
        self.log.close()


def write_overview(report, tree1, tree2, cycle_filter, results, netcdf_data=True, grib2_data=True, grib2_threads=1):
    report.banner("COMROOT COMPARISON")
    report.line(f"Tree 1:  {tree1}")
    report.line(f"Tree 2:  {tree2}")
    report.line(f"Cycles:  {cycle_filter or 'all'}")
    ignored_dirs = ", ".join(d + "/" for d in IGNORED_TOP_LEVEL_DIRS)
    report.line(f"Ignored: top-level {ignored_dirs}; files ending in {', '.join(IGNORED_EXTENSIONS)}")
    report.line("NetCDF variable values: " + ("compared" if netcdf_data else "not compared (--skip-netcdf-data)"))
    report.line("GRIB2 record values: " + (f"compared (wgrib2 threads per process: {grib2_threads})" if grib2_data
                                           else "not compared (--skip-grib2-data)"))
    report.line()
    report.line(f"  {'Cycle':<10}  {'Only in 1':>9}  {'Only in 2':>9}  "
                f"{'Content differs':>16}  {'Unreadable':>10}")
    for cycle in ordered_cycles(results):
        r = results[cycle]
        verdict = "identical" if r.identical() else "DIFFER"
        report.line(f"  {cycle:<10}  {len(r.only_in_1):>9}  {len(r.only_in_2):>9}  "
                    f"{len(r.mismatched):>16}  {len(r.unreadable):>10}  {verdict}",
                    None if r.identical() else RED)


def write_cycle_summary(report, cycle, r):
    """The per-cycle summary: file existence and the differing files (no diffs)."""
    report.banner("FILES OUTSIDE ANY CYCLE" if cycle == NO_CYCLE else f"CYCLE {cycle}")

    # ---- File existence ----
    report.subheader("File existence")
    report.line(f"  Only in tree 1: {len(r.only_in_1)}")
    for f in r.only_in_1:
        report.line(f"    {f}")
    report.line(f"  Only in tree 2: {len(r.only_in_2)}")
    for f in r.only_in_2:
        report.line(f"    {f}")

    # ---- Differing files, grouped by extension ----
    report.subheader("Content")
    report.line(f"  Shared files: {r.n_shared}    different: {len(r.mismatched)}"
                f"    unreadable: {len(r.unreadable)}")
    for ext, group in group_by_extension(r.mismatched):
        report.line(f"  {ext} ({len(group)}):")
        for f in group:
            notes = [f"{r.reasons[f]} differs"]
            if is_netcdf(f):
                notes.append(HEADER_LABELS[r.details[f][0]])
                if f in r.data_details:
                    notes.append(DATA_LABELS[r.data_details[f][0]])
            elif f in r.grib2:
                notes.append(GRIB2_LABELS[r.details[f][0]])
            report.line(f"    {f}  [{', '.join(notes)}]")
    if r.unreadable:
        report.line(f"  Unreadable ({len(r.unreadable)}):")
        for f, error in r.unreadable:
            report.line(f"    {f}: {error}")


def write_cycle_diffs(report, r):
    """Counts of differing and diffable files, then the diffs, grouped by extension."""
    n_netcdf = sum(1 for f in r.details if is_netcdf(f))
    n_text = len(r.details) - n_netcdf - len(r.grib2)
    report.banner("DIFFS")
    report.line(f"  Total different files: {len(r.mismatched)}")
    report.line(f"  Diffable files: {len(r.details)}")
    report.line(f"    NetCDF ({', '.join(NETCDF_EXTENSIONS)}), ncdump -h header diff: {n_netcdf}")
    report.line(f"    GRIB2, wgrib2 comparison of the records' values: {len(r.grib2)}")
    report.line(f"    text files, content diff: {n_text}")
    if r.data_details:
        report.line(f"  NetCDF files with a variable value comparison: {len(r.data_details)}")
    report.line(f"  Not diffable (other binary): {len(r.mismatched) - len(r.details)}")
    if not r.details:
        return
    num = 0
    for ext, group in group_by_extension(r.details):
        report.line()
        report.line(f"  {ext} ({len(group)})", BOLD)
        for f in group:
            num += 1
            what = "ncdump -h diff" if is_netcdf(f) else "GRIB2 record values" if f in r.grib2 else "text diff"
            report.line()
            report.line(f"  [{num}/{len(r.details)}] {f}  ({what})", BOLD)
            detail_status, text = r.details[f]
            if f in r.grib2:
                write_grib2_detail(report, detail_status, text)
            elif detail_status == "differ":
                report.diff(text, indent=6)
            elif detail_status == "identical":
                if is_netcdf(f) and f in r.data_details:
                    report.line("      headers are identical (dimensions, variables and attributes match)")
                elif is_netcdf(f):
                    report.line("      headers are identical (dimensions, variables and attributes "
                                "match); the files differ elsewhere, e.g. in the data values")
                else:
                    report.line("      no line differences (only line endings or the final "
                                "newline differ)")
            else:
                report.line(f"      {text}")
            if f in r.data_details:
                write_data_detail(report, *r.data_details[f])


def write_grib2_detail(report, grib2_status, text):
    """The result of the GRIB2 record value comparison."""
    report.line(f"      record values: {GRIB2_LABELS[grib2_status]}")
    if grib2_status == "differ":
        for line in text.splitlines():
            report.line(f"        {line}")
    elif grib2_status == "identical":
        report.line("        every record's values are equal and every record has a match; the files differ "
                    "only in how they are packed or in metadata the inventory does not show")
    else:
        report.line(f"        {text}")


def write_data_detail(report, data_status, text):
    """The result of the NetCDF variable value comparison, under a file's header diff."""
    report.line(f"      variable values: {DATA_LABELS[data_status]}")
    if data_status == "differ":
        for line in text.splitlines():
            report.line(f"        {line}")
    elif data_status == "identical":
        report.line("        every variable's values are equal; the files differ only in how they are "
                    "stored (e.g. compression, chunking, or the sign of a zero)")
    else:
        report.line(f"        {text}")


def group_by_extension(files):
    """Group files by extension: a list of (extension, sorted files), sorted by extension."""
    groups = defaultdict(list)
    for f in files:
        groups[extension_of(f)].append(f)
    return [(ext, sorted(groups[ext])) for ext in sorted(groups)]


# =============================================================================
# Main
# =============================================================================

def default_jobs():
    """A modest default that respects the CPUs this job is allowed to use."""
    return min(8, len(os.sched_getaffinity(0)))


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("tree1", help="first COMROOT/pslot directory")
    parser.add_argument("tree2", help="second COMROOT/pslot directory")
    parser.add_argument("-c", "--cycle", metavar="YYYYMMDDHH",
                        help="only compare this cycle (default: all cycles)")
    parser.add_argument("-j", "--jobs", type=int, default=default_jobs(),
                        help="number of files to compare in parallel (default: %(default)s)")
    parser.add_argument("--skip-netcdf-data", action="store_true",
                        help="for differing NetCDF files, diff only the headers; do not compare the variables' values")
    parser.add_argument("--skip-grib2-data", action="store_true",
                        help="for differing GRIB2 files, do not compare the records' values with wgrib2")
    parser.add_argument("--wgrib2-threads", type=int, default=1, metavar="N",
                        help="threads for each wgrib2 process (default: %(default)s). Files are already compared in "
                             "parallel (-j), so more threads mostly waste CPU time")
    args = parser.parse_args()

    if sys.version_info < (3, 11):
        version = ".".join(str(part) for part in sys.version_info[:3])
        sys.exit(f"ERROR: Python 3.11 or newer is required, this is {version} ({sys.executable})")
    for tree in (args.tree1, args.tree2):
        if not os.path.isdir(tree):
            sys.exit(f"ERROR: not a directory: {tree}")
    if args.cycle and not (len(args.cycle) == 10 and args.cycle.isdigit()):
        sys.exit(f"ERROR: cycle must be YYYYMMDDHH, got: {args.cycle}")
    if args.jobs < 1:
        sys.exit(f"ERROR: --jobs must be at least 1, got: {args.jobs}")
    if args.wgrib2_threads < 1:
        sys.exit(f"ERROR: --wgrib2-threads must be at least 1, got: {args.wgrib2_threads}")

    pslot1 = os.path.basename(os.path.normpath(args.tree1))
    pslot2 = os.path.basename(os.path.normpath(args.tree2))
    log_dir = os.path.join(find_gw_root(), "logs", "comroot-compare", f"{pslot1}_vs_{pslot2}")
    os.makedirs(log_dir, exist_ok=True)
    for name in os.listdir(log_dir):  # an earlier run's reports must not pass for this run's
        if name == "summary.log" or name.endswith(".diff"):
            os.remove(os.path.join(log_dir, name))

    # ---- Step 1: file existence ----
    status("Listing files...")
    files1 = list_files(args.tree1, args.cycle)
    files2 = list_files(args.tree2, args.cycle)
    status(f"Found {len(files1)} files in tree 1 and {len(files2)} files in tree 2")
    if not files1 and not files2:
        sys.exit("ERROR: no files to compare" + (f" for cycle {args.cycle}" if args.cycle else ""))

    results = defaultdict(CycleResult)  # cycle -> CycleResult
    for f in sorted(files1 - files2):
        results[cycle_of(f)].only_in_1.append(f)
    for f in sorted(files2 - files1):
        results[cycle_of(f)].only_in_2.append(f)

    # ---- Steps 2 and 3: compare every shared file, in parallel ----
    # Workers only compute; this process alone records the results. They are processes, not threads,
    # because the netCDF-C library (used for the NetCDF value comparison) is not thread-safe; each one
    # starts fresh ("spawn") so that it shares no library state with this process or with the others.
    shared = sorted(files1 & files2)
    status(f"Comparing {len(shared)} shared files using {args.jobs} jobs...")
    with ProcessPoolExecutor(max_workers=args.jobs, mp_context=multiprocessing.get_context(MULTIPROCESSING_START_METHOD)) as pool:
        futures = [pool.submit(compare_file, f, args.tree1, args.tree2,
                               not args.skip_netcdf_data, not args.skip_grib2_data, args.wgrib2_threads)
                   for f in shared]
        try:
            for num, future in enumerate(as_completed(futures), start=1):
                file_result = future.result()  # re-raises any unexpected error from a worker
                add_result(results[cycle_of(file_result.rel_path)], file_result)
                status(f"({num}/{len(shared)}) {file_result.outcome}: {file_result.rel_path}")
        except BaseException:
            for future in futures:  # an error stops the run: do not keep comparing the other files
                future.cancel()
            raise

    # Files finish in any order; sort so the report does not depend on that.
    for r in results.values():
        r.mismatched.sort()
        r.unreadable.sort()

    # ---- Write the report (to stdout and the log) ----
    identical = all(r.identical() for r in results.values())
    report = Report(os.path.join(log_dir, "summary.log"), echo=True)
    write_overview(report, args.tree1, args.tree2, args.cycle, results,
                   not args.skip_netcdf_data, not args.skip_grib2_data, args.wgrib2_threads)
    for cycle in ordered_cycles(results):
        write_cycle_summary(report, cycle, results[cycle])
    report.line()
    report.line("RESULT: trees are bit-for-bit IDENTICAL" if identical
                else "RESULT: trees DIFFER", BOLD)
    report.close()

    # One .diff file per cycle: that cycle's summary, then its diffs (file only, not stdout)
    for cycle in ordered_cycles(results):
        diff_report = Report(os.path.join(log_dir, f"{cycle.replace(' ', '_')}.diff"), echo=False)
        write_cycle_summary(diff_report, cycle, results[cycle])
        write_cycle_diffs(diff_report, results[cycle])
        diff_report.close()

    status(f"Logs written to {log_dir}")
    return 0 if identical else 1


if __name__ == "__main__":
    sys.exit(main())
