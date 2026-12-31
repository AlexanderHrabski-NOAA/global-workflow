"""Tests for dev/test/compare_comroot.py, the COMROOT/pslot tree comparison utility."""

import importlib.util
import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest

# .../dev/ci/scripts/unittests/<this file> -> repository root is four levels up from the directory
HOMEglobal = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(HOMEglobal / "dev" / "test"))

import compare_comroot  # noqa: E402
from compare_comroot import NO_CYCLE  # noqa: E402

CYCLE = "2021122018"
CYCLE_DIR = "gdas.20211220/18"

need_netcdf = pytest.mark.skipif(shutil.which("ncdump") is None or shutil.which("ncgen") is None,
                                 reason="ncdump and ncgen (netcdf-bin) are required")

need_wgrib2 = pytest.mark.skipif(shutil.which(os.environ.get("WGRIB2") or "wgrib2") is None,
                                 reason="wgrib2 is required (load the wgrib2 module or set $WGRIB2)")

need_netcdf4 = pytest.mark.skipif(importlib.util.find_spec("netCDF4") is None,
                                  reason="the netCDF4 Python module is required")

CDL = """netcdf t {{
dimensions:
    x = 2 ;
variables:
    float v(x) ;
        v:units = "{units}" ;
data:
    v = 1, {second} ;
}}
"""


# -----------------------------------------------------------------------------
# Helpers and fixtures
# -----------------------------------------------------------------------------

def write(root, rel_path, data):
    """Write str or bytes to root/rel_path, creating directories. Returns the path."""
    path = Path(root) / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data)
    else:
        path.write_bytes(data)
    return path


def make_nc(root, rel_path, units="K", second=2, cdl=None, kind="nc3"):
    """Create a small NetCDF file with ncgen, from the default CDL or the given CDL text."""
    cdl = write(root, rel_path + ".cdl", cdl or CDL.format(units=units, second=second))
    nc = Path(root) / rel_path
    subprocess.run(["ncgen", "-k", kind, "-o", str(nc), str(cdl)], check=True)
    cdl.unlink()
    return nc


@pytest.fixture
def trees(tmp_path):
    """Two empty COMROOT/pslot directories (different pslot names, as in _t1 and _t2 runs)."""
    t1 = tmp_path / "comroot1" / "pslot_t1"
    t2 = tmp_path / "comroot2" / "pslot_t2"
    t1.mkdir(parents=True)
    t2.mkdir(parents=True)
    return t1, t2


@pytest.fixture
def gw_root(tmp_path, monkeypatch):
    """Point the utility at a temporary global-workflow root so its logs stay out of the checkout."""
    root = tmp_path / "gw"
    root.mkdir()
    monkeypatch.setenv("HOMEglobal", str(root))
    return root


@pytest.fixture
def log_dir(gw_root):
    return gw_root / "logs" / "comroot-compare" / "pslot_t1_vs_pslot_t2"


@pytest.fixture
def run_main(monkeypatch, gw_root):
    """Run main() with the given command-line arguments and return its exit status.

    The worker processes are normally started with "spawn", which makes each one import the main
    program (here pytest, about half a second) again. To keep the tests quick they are forked with
    2 workers instead, unless the test passes -j: those tests use the real start method.
    """
    def run(*args):
        args = [str(a) for a in args]
        quick = "-j" not in args and "--jobs" not in args
        if quick:
            args = ["-j", "2", *args]
        monkeypatch.setattr(compare_comroot, "MULTIPROCESSING_START_METHOD", "fork" if quick else "spawn")
        monkeypatch.setattr(sys, "argv", ["compare_comroot.py", *args])
        return compare_comroot.main()
    return run


# -----------------------------------------------------------------------------
# Pure helper functions
# -----------------------------------------------------------------------------

@pytest.mark.parametrize("rel_path, expected", [
    ("gdas.20211220/18/model/atmos/f.nc", "2021122018"),
    ("gfs.20211220/00/a", "2021122000"),
    ("gdas.20211220/18", NO_CYCLE),            # too short: no file inside the cycle directory
    ("fix/readme.dat", NO_CYCLE),
    ("a/b/c", NO_CYCLE),
    ("gdas.2021122/18/f", NO_CYCLE),           # date too short
    ("gdas.2021122a/18/f", NO_CYCLE),          # date not numeric
    ("gdas.20211220/1/f", NO_CYCLE),           # hour too short
    ("gdas.20211220/ab/f", NO_CYCLE),          # hour not numeric
    ("nodot20211220/18/f", NO_CYCLE),
])
def test_cycle_of(rel_path, expected):
    assert compare_comroot.cycle_of(rel_path) == expected


def test_extension_of():
    assert compare_comroot.extension_of("a/b.nc") == ".nc"
    assert compare_comroot.extension_of("a/b.tar.gz") == ".gz"
    assert compare_comroot.extension_of("a/noext") == "(none)"


def test_is_netcdf():
    assert compare_comroot.is_netcdf("a.nc")
    assert compare_comroot.is_netcdf("a.nc4")
    assert not compare_comroot.is_netcdf("a.nc.gz")
    assert not compare_comroot.is_netcdf("a.txt")


def test_group_by_extension():
    groups = compare_comroot.group_by_extension(["b.nc", "a.nc", "c", "d.tar"])
    assert groups == [("(none)", ["c"]), (".nc", ["a.nc", "b.nc"]), (".tar", ["d.tar"])]


def test_ordered_cycles_puts_no_cycle_last():
    results = {"2021122100": 1, NO_CYCLE: 2, "2021122018": 3}
    assert compare_comroot.ordered_cycles(results) == ["2021122018", "2021122100", NO_CYCLE]
    assert compare_comroot.ordered_cycles({"2021122018": 1}) == ["2021122018"]


def test_unified_diff():
    assert compare_comroot.unified_diff(["a", "b"], ["a", "b"], "p1", "p2") == ""
    diff = compare_comroot.unified_diff(["a", "b"], ["a", "c"], "p1", "p2")
    assert "--- p1" in diff and "+++ p2" in diff
    assert "-b" in diff.splitlines() and "+c" in diff.splitlines()


@pytest.mark.parametrize("data, expected", [
    (b"plain ascii\n", True),
    ("caf\u00e9 \u2603\n".encode(), True),
    (b"has a nul \0 byte", False),
    (b"\xff\xfe invalid utf-8", False),
    (b"", True),
    # a two-byte character cut in half by the 8192-byte read must still count as text
    (b"a" * 8191 + "\u00e9".encode(), True),
])
def test_is_text(tmp_path, data, expected):
    path = write(tmp_path, "f", data)
    assert compare_comroot.is_text(str(path)) is expected


def test_find_gw_root_uses_homeglobal(monkeypatch, tmp_path):
    monkeypatch.setenv("HOMEglobal", str(tmp_path))
    assert compare_comroot.find_gw_root() == str(tmp_path)


def test_find_gw_root_falls_back_to_git(monkeypatch):
    monkeypatch.delenv("HOMEglobal", raising=False)
    assert os.path.samefile(compare_comroot.find_gw_root(), HOMEglobal)


# -----------------------------------------------------------------------------
# list_files
# -----------------------------------------------------------------------------

def test_list_files_ignore_rules(trees):
    root, _ = trees
    for rel in ("logs/a.dat",             # top-level logs/ is ignored
                "c.txt", "d.log",         # ignored extensions
                "sub/logs/b.dat",         # only the TOP-level logs/ is ignored
                "e.txt.gz", "f.tar", "g.dat"):  # archives and compressed files are compared
        write(root, rel, "x")
    assert compare_comroot.list_files(str(root)) == {"sub/logs/b.dat", "e.txt.gz", "f.tar", "g.dat"}


def test_list_files_cycle_filter(trees):
    root, _ = trees
    write(root, f"{CYCLE_DIR}/a.dat", "x")
    write(root, "gdas.20211220/12/b.dat", "x")
    write(root, "top.dat", "x")
    assert compare_comroot.list_files(str(root), CYCLE) == {f"{CYCLE_DIR}/a.dat"}
    assert len(compare_comroot.list_files(str(root))) == 3


def test_list_files_includes_symlinks_even_broken(trees):
    root, _ = trees
    write(root, "real.dat", "x")
    os.symlink("real.dat", root / "good_link")
    os.symlink("does_not_exist", root / "broken_link")
    assert compare_comroot.list_files(str(root)) == {"real.dat", "good_link", "broken_link"}


def test_list_files_follows_directory_symlinks(trees):
    root, _ = trees
    write(root, "real/f.dat", "x")
    os.symlink("real", root / "dir_link")
    assert compare_comroot.list_files(str(root)) == {"real/f.dat", "dir_link/f.dat"}


@pytest.mark.parametrize("links", [
    {"sub/up": ".."},                                    # back to a parent
    {"x": "../../ext", "../../ext/back": "../pslot/root"},  # through a directory outside the tree
])
def test_list_files_symlink_loop_is_an_error(tmp_path, links):
    root = tmp_path / "pslot" / "root"
    (root / "sub").mkdir(parents=True)
    (tmp_path / "ext").mkdir()
    for link, target in links.items():
        os.symlink(target, os.path.normpath(root / link))
    with pytest.raises(SystemExit, match="symlink loop"):
        compare_comroot.list_files(str(root))


@pytest.mark.skipif(os.geteuid() == 0, reason="root can list any directory")
@pytest.mark.parametrize("locked", ["sub", "."])
def test_list_files_unlistable_directory_is_an_error(trees, locked):
    root, _ = trees
    write(root, "sub/f.dat", "x")
    (root / locked).chmod(0)
    try:
        with pytest.raises(SystemExit, match="cannot list directory"):
            compare_comroot.list_files(str(root))
    finally:
        (root / locked).chmod(0o755)


# -----------------------------------------------------------------------------
# compare_file
# -----------------------------------------------------------------------------

def compare(trees, rel_path="f.dat", **kwargs):
    return compare_comroot.compare_file(rel_path, str(trees[0]), str(trees[1]), **kwargs)


def test_compare_file_identical(trees):
    write(trees[0], "f.dat", b"\0\1\2")
    write(trees[1], "f.dat", b"\0\1\2")
    result = compare(trees)
    assert result.outcome == "identical"
    assert result.detail is None


def test_compare_file_size_differs(trees):
    write(trees[0], "f.dat", b"\0\1\2")
    write(trees[1], "f.dat", b"\0\1\2\3")
    result = compare(trees)
    assert (result.outcome, result.reason) == ("differ", "size")


def test_compare_file_same_size_different_checksum(trees):
    write(trees[0], "f.dat", b"\0\1\2")
    write(trees[1], "f.dat", b"\0\1\3")
    result = compare(trees)
    assert (result.outcome, result.reason) == ("differ", "checksum")
    assert result.detail is None  # binary: listed but not examined further


def test_compare_file_text_diff(trees):
    write(trees[0], "f.dat", "one\ntwo\n")
    write(trees[1], "f.dat", "one\nTWO\n")
    result = compare(trees)
    assert result.outcome == "differ"
    status, text = result.detail
    assert status == "differ"
    assert "-two" in text and "+TWO" in text


def test_compare_file_text_differs_only_in_line_endings(trees):
    write(trees[0], "f.dat", b"a\nb\n")
    write(trees[1], "f.dat", b"a\r\nb\r\n")
    result = compare(trees)
    assert result.outcome == "differ"  # still a byte difference, so it is reported
    assert result.detail == ("identical", "")


def test_compare_file_mixed_text_and_binary_has_no_detail(trees):
    write(trees[0], "f.dat", b"text only\n")
    write(trees[1], "f.dat", b"binary \0 data\n")
    assert compare(trees).detail is None


def test_compare_file_large_text_diff_skipped(trees, monkeypatch):
    monkeypatch.setattr(compare_comroot, "MAX_TEXT_DIFF_BYTES", 10)
    write(trees[0], "f.dat", "a" * 20)
    write(trees[1], "f.dat", "b" * 20)
    status, text = compare(trees).detail
    assert status == "unavailable"
    assert "diff skipped" in text


def test_compare_file_broken_symlink_is_unreadable(trees):
    write(trees[0], "f.dat", "x")
    os.symlink("does_not_exist", trees[1] / "f.dat")
    result = compare(trees)
    assert result.outcome == "unreadable"
    assert result.error


def test_compare_file_unexpected_errors_propagate(trees, monkeypatch):
    """A validation tool must never skip a file silently, so only OSError is tolerated."""
    def boom(path):
        raise RuntimeError("boom")
    monkeypatch.setattr(compare_comroot, "checksum", boom)
    write(trees[0], "f.dat", "same")
    write(trees[1], "f.dat", "same")
    with pytest.raises(RuntimeError):
        compare(trees)


# -----------------------------------------------------------------------------
# NetCDF header comparison
# -----------------------------------------------------------------------------

@need_netcdf
def test_netcdf_header_difference(trees):
    make_nc(trees[0], "f.nc", units="K")
    make_nc(trees[1], "f.nc", units="C")
    result = compare(trees, "f.nc")
    assert result.outcome == "differ"
    status, text = result.detail
    assert status == "differ"
    assert '-\t\tv:units = "K"' in text and '+\t\tv:units = "C"' in text


@need_netcdf
def test_netcdf_data_only_difference_has_identical_headers(trees):
    make_nc(trees[0], "f.nc", second=2)
    make_nc(trees[1], "f.nc", second=3)
    result = compare(trees, "f.nc")
    assert result.outcome == "differ"
    assert result.detail == ("identical", "")


@need_netcdf
def test_netcdf_identical_files(trees):
    make_nc(trees[0], "f.nc")
    make_nc(trees[1], "f.nc")
    assert compare(trees, "f.nc").outcome == "identical"


@need_netcdf
def test_netcdf_header_with_non_utf8_bytes(trees):
    """Latin-1 attributes (e.g. a degree sign) must not crash, and different bytes must still show."""
    for tree, byte in zip(trees, (b"\xb0", b"\xb1")):
        cdl = write(tree, "f.cdl", b'netcdf t { :units = "' + byte + b'" ; }')  # ncgen garbles \x escapes
        subprocess.run(["ncgen", "-o", str(tree / "f.nc"), str(cdl)], check=True)
    status, text = compare(trees, "f.nc").detail
    assert status == "differ"
    assert r"\xb0" in text and r"\xb1" in text


@need_netcdf
def test_compare_headers_ncdump_failure_is_unavailable(trees):
    write(trees[0], "f.nc", b"not a netcdf file")
    write(trees[1], "f.nc", b"also not netcdf!")
    status, text = compare_comroot.compare_headers(str(trees[0] / "f.nc"), str(trees[1] / "f.nc"))
    assert status == "unavailable"
    assert "ncdump -h failed" in text


def test_compare_headers_without_ncdump_is_unavailable(monkeypatch):
    def no_ncdump(*args, **kwargs):
        raise FileNotFoundError("ncdump")
    monkeypatch.setattr(subprocess, "run", no_ncdump)
    status, text = compare_comroot.compare_headers("a.nc", "b.nc")
    assert status == "unavailable"
    assert "ncdump not found" in text


# -----------------------------------------------------------------------------
# End to end: main()
# -----------------------------------------------------------------------------

def read_logs(log_dir):
    return {p.name: p.read_text() for p in sorted(log_dir.iterdir())}


def test_main_identical_trees(trees, run_main, log_dir):
    for tree in trees:
        write(tree, f"{CYCLE_DIR}/model/a.dat", b"\0\1\2")
        write(tree, "fix/b.dat", "same")
    assert run_main(*trees) == 0
    logs = read_logs(log_dir)
    assert "RESULT: trees are bit-for-bit IDENTICAL" in logs["summary.log"]
    assert set(logs) == {"summary.log", f"{CYCLE}.diff", "no_cycle.diff"}


def test_main_ignored_files_do_not_cause_differences(trees, run_main):
    write(trees[0], "logs/job.dat", "one")
    write(trees[1], "logs/job.dat", "two")
    write(trees[0], f"{CYCLE_DIR}/run.log", "one")
    write(trees[1], f"{CYCLE_DIR}/run.txt", "two")
    write(trees[0], f"{CYCLE_DIR}/a.dat", "same")
    write(trees[1], f"{CYCLE_DIR}/a.dat", "same")
    assert run_main(*trees) == 0


def test_main_reports_files_present_in_only_one_tree(trees, run_main, log_dir):
    write(trees[0], f"{CYCLE_DIR}/common.dat", "x")
    write(trees[1], f"{CYCLE_DIR}/common.dat", "x")
    write(trees[0], f"{CYCLE_DIR}/only1.dat", "x")
    write(trees[1], f"{CYCLE_DIR}/only2.dat", "x")
    assert run_main(*trees) == 1
    summary = read_logs(log_dir)["summary.log"]
    assert "Only in tree 1: 1\n    " + f"{CYCLE_DIR}/only1.dat" in summary
    assert "Only in tree 2: 1\n    " + f"{CYCLE_DIR}/only2.dat" in summary
    assert "RESULT: trees DIFFER" in summary


def test_main_content_difference_writes_per_cycle_diff(trees, run_main, log_dir):
    write(trees[0], f"{CYCLE_DIR}/a.dat", "old line\n")
    write(trees[1], f"{CYCLE_DIR}/a.dat", "new line\n")
    assert run_main(*trees) == 1
    logs = read_logs(log_dir)
    assert f"{CYCLE_DIR}/a.dat  [checksum differs]" in logs["summary.log"]  # same size, different bytes
    diff = logs[f"{CYCLE}.diff"]
    assert "-old line" in diff and "+new line" in diff
    assert "Total different files: 1" in diff
    # the per-cycle diffs are kept out of summary.log
    assert "-old line" not in logs["summary.log"]


def test_main_files_outside_any_cycle_go_to_no_cycle_diff(trees, run_main, log_dir):
    write(trees[0], "fix/a.dat", "old\n")
    write(trees[1], "fix/a.dat", "new\n")
    assert run_main(*trees) == 1
    logs = read_logs(log_dir)
    assert "FILES OUTSIDE ANY CYCLE" in logs["summary.log"]
    assert "-old" in logs["no_cycle.diff"] and "+new" in logs["no_cycle.diff"]


def test_main_cycle_option_restricts_comparison(trees, run_main):
    for tree in trees:
        write(tree, f"{CYCLE_DIR}/a.dat", "same")
    write(trees[0], "gdas.20211221/00/b.dat", "old")
    write(trees[1], "gdas.20211221/00/b.dat", "new")
    write(trees[0], "fix/c.dat", "old")
    write(trees[1], "fix/c.dat", "new")
    assert run_main(*trees) == 1
    assert run_main("-c", CYCLE, *trees) == 0
    assert run_main("-c", "2021122100", *trees) == 1


def test_main_cycle_option_skips_other_cycles_existence_check(trees, run_main):
    for tree in trees:
        write(tree, f"{CYCLE_DIR}/a.dat", "same")
    write(trees[0], "gdas.20211221/00/only1.dat", "x")
    assert run_main("-c", CYCLE, *trees) == 0


def test_main_logs_do_not_depend_on_jobs(trees, run_main, log_dir):
    for i in range(20):
        for tree in trees:
            write(tree, f"{CYCLE_DIR}/f{i:02d}.dat", f"line {i}\n")
        if i % 3 == 0:
            write(trees[1], f"{CYCLE_DIR}/f{i:02d}.dat", f"changed {i}\n")
        if i % 7 == 0:
            write(trees[0], f"gdas.20211221/00/g{i}.dat", "x")
            write(trees[1], f"fix/h{i}.dat", "x")
    assert run_main("-j", 1, *trees) == 1
    serial = read_logs(log_dir)
    assert run_main("-j", 4, *trees) == 1
    assert read_logs(log_dir) == serial


def test_main_log_dir_name_ignores_trailing_slash(trees, run_main, log_dir):
    for tree in trees:
        write(tree, "fix/a.dat", "same")
    assert run_main(f"{trees[0]}/", f"{trees[1]}/") == 0
    assert (log_dir / "summary.log").is_file()


@pytest.mark.parametrize("args", [[], ["-c", "2099010100"]])
def test_main_nothing_to_compare_is_an_error(trees, run_main, args):
    if args:  # the trees have files, but none in the requested cycle
        for tree in trees:
            write(tree, f"{CYCLE_DIR}/a.dat", "same")
    with pytest.raises(SystemExit, match="no files to compare"):
        run_main(*args, *trees)


def test_main_removes_reports_of_an_earlier_run(trees, run_main, log_dir):
    for tree in trees:
        write(tree, f"{CYCLE_DIR}/a.dat", "same")
        write(tree, "gdas.20211221/00/b.dat", "same")
    assert run_main(*trees) == 0
    (log_dir / "notes").write_text("not a report")
    assert run_main("-c", CYCLE, *trees) == 0
    assert set(read_logs(log_dir)) == {"summary.log", f"{CYCLE}.diff", "notes"}


def test_main_unreadable_file_counts_as_difference(trees, run_main, log_dir):
    write(trees[0], f"{CYCLE_DIR}/a.dat", "x")
    (trees[1] / CYCLE_DIR).mkdir(parents=True)
    os.symlink("does_not_exist", trees[1] / CYCLE_DIR / "a.dat")
    assert run_main(*trees) == 1
    assert "Unreadable (1)" in read_logs(log_dir)["summary.log"]


@need_netcdf
def test_main_netcdf_header_difference_is_reported(trees, run_main, log_dir):
    make_nc(trees[0], f"{CYCLE_DIR}/f.nc", units="K")
    make_nc(trees[1], f"{CYCLE_DIR}/f.nc", units="C")
    assert run_main(*trees) == 1
    logs = read_logs(log_dir)
    assert "headers DIFFER" in logs["summary.log"]
    assert "ncdump -h diff" in logs[f"{CYCLE}.diff"]


def test_main_rejects_old_python(trees, run_main, log_dir, monkeypatch):
    monkeypatch.setattr(sys, "version_info", (3, 10, 12))
    with pytest.raises(SystemExit, match="3.11 or newer is required, this is 3.10.12"):
        run_main(*trees)
    assert not log_dir.exists()  # refused before anything is touched


def test_main_rejects_missing_directory(trees, run_main, tmp_path):
    with pytest.raises(SystemExit, match="not a directory"):
        run_main(trees[0], tmp_path / "missing")


@pytest.mark.parametrize("cycle", ["2021", "20211220180", "2021122a18", "YYYYMMDDHH"])
def test_main_rejects_bad_cycle(trees, run_main, cycle):
    with pytest.raises(SystemExit, match="cycle must be YYYYMMDDHH"):
        run_main("-c", cycle, *trees)


@pytest.mark.parametrize("jobs", ["0", "-2"])
def test_main_rejects_bad_jobs(trees, run_main, jobs):
    with pytest.raises(SystemExit, match="--jobs must be at least 1"):
        run_main("-j", jobs, *trees)


# -----------------------------------------------------------------------------
# NetCDF variable values (compare_data)
# -----------------------------------------------------------------------------

def cdl_float(values, dims="x = 2", name="v"):
    """CDL for a file with one float variable (values is the text after 'v = ')."""
    dim_names = ", ".join(d.split("=")[0].strip() for d in dims.split(";"))
    return f"netcdf t {{ dimensions: {dims} ; variables: float {name}({dim_names}) ; data: {name} = {values} ; }}"


def data_of(trees, cdl1, cdl2, kind1="nc3", kind2="nc3"):
    """Create f.nc in each tree from CDL text and return compare_data's result."""
    make_nc(trees[0], "f.nc", cdl=cdl1, kind=kind1)
    make_nc(trees[1], "f.nc", cdl=cdl2, kind=kind2)
    return compare_comroot.compare_data(str(trees[0] / "f.nc"), str(trees[1] / "f.nc"))


def test_chunk_indices(monkeypatch):
    monkeypatch.setattr(compare_comroot, "NETCDF_CHUNK_BYTES", 100)

    def pieces(shape, itemsize=8):
        return list(compare_comroot.chunk_indices(shape, itemsize))

    # 5 values of 8 bytes per row -> 40 bytes per row -> 2 rows per piece
    assert pieces((5, 5)) == [(slice(0, 2),), (slice(2, 4),), (slice(4, 5),)]
    # (time, level, x): one time step is too big, so it is cut by level
    assert pieces((1, 3, 10)) == [(0, slice(0, 1)), (0, slice(1, 2)), (0, slice(2, 3))]
    assert pieces(()) == [Ellipsis]
    assert pieces((0, 3)) == []
    # a single value bigger than the limit is still read
    assert pieces((2,), 200) == [(slice(0, 1),), (slice(1, 2),)]
    # a disk chunk bigger than the limit raises it: 200 bytes -> 2 levels of 80 bytes per piece
    assert list(compare_comroot.chunk_indices((1, 3, 10), 8, 200)) == [(0, slice(0, 2)), (0, slice(2, 3))]


class FakeVariable:
    """A stand-in for a netCDF4 variable that records how it is read."""

    def __init__(self, data, chunks):
        self.data, self.chunks, self.reads = data, chunks, []
        self.shape, self.dtype = data.shape, data.dtype

    def chunking(self):
        return self.chunks

    def __getitem__(self, index):
        self.reads.append(index)
        return self.data[index]


@pytest.mark.parametrize("chunks, n_reads", [
    ([1, 1, 2, 5], 3),   # one level per disk chunk: read a level at a time, despite the smaller limit
    ([1, 3, 2, 5], 1),   # the whole field is one disk chunk
    ("contiguous", 18),  # not chunked: the limit applies (2 values per piece)
    (None, 18),          # what netCDF3 files report
])
def test_value_blocks_never_reads_less_than_a_disk_chunk(monkeypatch, chunks, n_reads):
    np = pytest.importorskip("numpy")
    monkeypatch.setattr(compare_comroot, "NETCDF_CHUNK_BYTES", 8)
    data = np.arange(30, dtype="f4").reshape(1, 3, 2, 5)
    var1, var2 = FakeVariable(data, chunks), FakeVariable(data, "contiguous")  # the larger chunk counts
    blocks = list(compare_comroot.value_blocks(var1, var2, np))
    assert len(var1.reads) == len(var2.reads) == n_reads
    assert np.concatenate([a for a, _ in blocks]).tolist() == list(range(30))


@pytest.mark.parametrize("shape", [(7,), (1, 6, 5), (3, 4, 5), (2, 1, 3, 4), (4, 30)])
@pytest.mark.parametrize("limit", [1, 24, 100, 10000])
def test_chunk_indices_covers_every_value_once_within_the_limit(monkeypatch, shape, limit):
    np = pytest.importorskip("numpy")
    monkeypatch.setattr(compare_comroot, "NETCDF_CHUNK_BYTES", limit)
    seen = np.zeros(shape, dtype="f4")
    for index in compare_comroot.chunk_indices(shape, 4):
        assert seen[index].nbytes <= max(limit, 4)
        seen[index] += 1
    assert (seen == 1).all()


@need_netcdf
@need_netcdf4
def test_data_value_difference(trees):
    status, text = data_of(trees, cdl_float("1, 2"), cdl_float("1, 3.5"))
    assert status == "differ"
    assert "1 of 1 variables differ:" in text
    assert "v(x): 1 of 2 values differ, max abs difference 1.5" in text


@pytest.mark.parametrize("n, extra", [(21, 1), (25, 5)])
def test_cap_lines_counts_the_lines_left_out(n, extra):
    """Needs no NetCDF or GRIB2 tools, unlike the tests of the capped reports."""
    lines = compare_comroot.cap_lines([str(i) for i in range(n)], "hint")
    assert len(lines) == compare_comroot.MAX_DETAIL_LINES + 1
    assert lines[-1] == f"... and {extra} additional; hint"


def many_vars_cdl(n, value):
    """CDL with n float variables v0..v{n-1}, each holding `value`."""
    decl = " ".join(f"float v{i}(x) ;" for i in range(n))
    data = " ".join(f"v{i} = {value} ;" for i in range(n))
    return f"netcdf t {{ dimensions: x = 2 ; variables: {decl} data: {data} }}"


@need_netcdf
@need_netcdf4
@pytest.mark.parametrize("n, shown, extra", [(20, 20, 0), (25, 20, 5)])
def test_data_detail_is_capped(trees, n, shown, extra):
    status, text = data_of(trees, many_vars_cdl(n, "1, 2"), many_vars_cdl(n, "1, 3"))
    assert status == "differ"
    lines = text.splitlines()
    assert lines[0] == f"{n} of {n} variables differ:"
    assert sum("values differ" in line for line in lines) == shown
    if extra:
        assert lines[-1].startswith(f"... and {extra} additional;") and "nccmp.sh" in lines[-1]
    else:
        assert "additional" not in text


@need_netcdf
@need_netcdf4
def test_data_identical_values_in_differently_stored_files(trees):
    cdl = cdl_float("1, 2")
    assert data_of(trees, cdl, cdl, kind1="nc3", kind2="nc4") == ("identical", "")
    assert (trees[0] / "f.nc").read_bytes() != (trees[1] / "f.nc").read_bytes()


@need_netcdf
@need_netcdf4
def test_data_ignores_attributes(trees):
    """Attributes are the header diff's job: files differing only in an attribute have equal data."""
    make_nc(trees[0], "f.nc", units="K")
    make_nc(trees[1], "f.nc", units="C")
    assert compare_comroot.compare_data(str(trees[0] / "f.nc"), str(trees[1] / "f.nc")) == ("identical", "")


@need_netcdf
@need_netcdf4
def test_data_nan_equals_nan_but_not_a_number(trees):
    assert data_of(trees, cdl_float("1, NaNf"), cdl_float("1, NaNf")) == ("identical", "")
    status, text = data_of(trees, cdl_float("1, NaNf"), cdl_float("1, 2"))
    assert status == "differ"
    assert "v(x): 1 of 2 values differ, 1 NaN/Inf mismatches" in text  # no finite difference to report


@need_netcdf
@need_netcdf4
def test_data_sign_of_zero_is_not_a_difference(trees):
    assert data_of(trees, cdl_float("0, 1"), cdl_float("-0.f, 1")) == ("identical", "")


@need_netcdf
@need_netcdf4
def test_data_integers_are_compared_exactly(trees):
    cdl = "netcdf t {{ dimensions: x = 2 ; variables: int64 n(x) ; data: n = 1, {} ; }}"
    status, text = data_of(trees, cdl.format(2**53), cdl.format(2**53 + 1), "nc4", "nc4")
    assert status == "differ"  # equal after conversion to float64, different as integers
    assert "n(x): 1 of 2 values differ" in text


@need_netcdf
@need_netcdf4
@pytest.mark.parametrize("kind, dims, values, changed", [
    ("int", "(x)", "{1, 2}, {3}", "{1, 9}, {3}"),
    ("int", "(x)", "{1, 2}, {3}", "{1}, {3}"),                  # an element changes length
    ("float", "(x)", "{NaNf}, {2, 3}", "{NaNf}, {2, 9}"),
    ("float", "", "{NaNf, 2}", "{NaNf, 9}"),                    # a scalar is read as a plain array
])
def test_data_variable_length_arrays(trees, kind, dims, values, changed):
    cdl = "netcdf t {{ types: {}(*) vl ; dimensions: x = 2 ; variables: vl v{} ; data: v = {} ; }}"
    same = cdl.format(kind, dims, values)
    assert data_of(trees, same, same, "nc4", "nc4") == ("identical", "")
    status, text = data_of(trees, same, cdl.format(kind, dims, changed), "nc4", "nc4")
    assert status == "differ"
    assert "values differ" in text


@need_netcdf
@need_netcdf4
def test_data_strings(trees):
    cdl = 'netcdf t {{ dimensions: x = 2 ; variables: string s(x) ; data: s = "a", "{}" ; }}'
    assert data_of(trees, cdl.format("bb"), cdl.format("bb"), "nc4", "nc4") == ("identical", "")
    status, text = data_of(trees, cdl.format("bb"), cdl.format("bc"), "nc4", "nc4")
    assert status == "differ"
    assert "s(x): values differ" in text


@need_netcdf
@need_netcdf4
def test_data_variable_only_in_one_file_and_shape_mismatch(trees):
    one = "netcdf t { dimensions: x = 2 ; variables: float a(x), b(x) ; data: a = 1, 2 ; b = 3, 4 ; }"
    two = "netcdf t { dimensions: x = 3 ; variables: float a(x) ; data: a = 1, 2, 3 ; }"
    status, text = data_of(trees, one, two)
    assert status == "differ"
    assert "2 of 2 variables differ:" in text
    assert "a(x): shape differs, (2,) vs (3,)" in text
    assert "b: only in file 1" in text


@need_netcdf
@need_netcdf4
@pytest.mark.parametrize("leading", ["", "t = 1 ; "])  # history files have a time dimension of length 1
def test_data_chunked_reading_finds_every_difference(trees, monkeypatch, leading):
    monkeypatch.setattr(compare_comroot, "NETCDF_CHUNK_BYTES", 16)  # 2 rows of 2 floats per piece
    monkeypatch.setattr(compare_comroot, "COMPARE_BLOCK_VALUES", 3)
    rows = 11
    values1 = ", ".join(str(i) for i in range(2 * rows))
    values2 = ", ".join(str(i + (5 if i in (1, 21) else 0)) for i in range(2 * rows))  # first and last piece
    dims = f"{leading}y = {rows} ; x = 2"
    status, text = data_of(trees, cdl_float(values1, dims), cdl_float(values2, dims))
    assert status == "differ"
    assert "y, x): 2 of 22 values differ, max abs difference 5" in text


@need_netcdf
@need_netcdf4
def test_data_compressed_chunked_files(trees, monkeypatch):
    monkeypatch.setattr(compare_comroot, "NETCDF_CHUNK_BYTES", 4)  # smaller than one disk chunk
    cdl = ("netcdf t {{ dimensions: t = 1 ; z = 3 ; x = 2 ; variables: float v(t, z, x) ; "
           "v:_ChunkSizes = 1, 1, 2 ; v:_DeflateLevel = 1 ; data: v = 1, 2, 3, 4, 5, {} ; }}")
    status, text = data_of(trees, cdl.format(6), cdl.format(9), "nc4", "nc4")
    assert status == "differ"
    assert "v(t, z, x): 1 of 6 values differ, max abs difference 3" in text


@need_netcdf
@need_netcdf4
def test_data_non_numeric_variables(trees):
    cdl = 'netcdf t {{ dimensions: n = 3 ; variables: char c(n) ; data: c = "{}" ; }}'
    assert data_of(trees, cdl.format("abc"), cdl.format("abc")) == ("identical", "")
    status, text = data_of(trees, cdl.format("abc"), cdl.format("abd"))
    assert status == "differ"
    assert "c(n): values differ" in text


@need_netcdf4
def test_data_unreadable_file_is_unavailable(trees):
    write(trees[0], "f.nc", b"not a netcdf file")
    write(trees[1], "f.nc", b"also not netcdf!")
    status, text = compare_comroot.compare_data(str(trees[0] / "f.nc"), str(trees[1] / "f.nc"))
    assert status == "unavailable"
    assert "could not read the NetCDF data" in text


def test_data_without_netcdf4_module_is_unavailable(monkeypatch):
    monkeypatch.setitem(sys.modules, "netCDF4", None)  # makes "import netCDF4" fail
    status, text = compare_comroot.compare_data("a.nc", "b.nc")
    assert status == "unavailable"
    assert "netCDF4 Python module was not found" in text


@need_netcdf
def test_compare_file_netcdf_data_can_be_skipped(trees):
    make_nc(trees[0], "f.nc", second=2)
    make_nc(trees[1], "f.nc", second=3)
    assert compare(trees, "f.nc").data_detail is not None
    result = compare(trees, "f.nc", netcdf_data=False)
    assert result.outcome == "differ"
    assert result.detail == ("identical", "")  # the header diff still runs
    assert result.data_detail is None


@need_netcdf
@need_netcdf4
def test_main_reports_netcdf_values_and_flag_skips_them(trees, run_main, log_dir):
    make_nc(trees[0], f"{CYCLE_DIR}/f.nc", second=2)
    make_nc(trees[1], f"{CYCLE_DIR}/f.nc", second=3)

    assert run_main(*trees) == 1
    logs = read_logs(log_dir)
    assert "NetCDF variable values: compared" in logs["summary.log"]
    assert "data DIFFER" in logs["summary.log"]
    diff = logs[f"{CYCLE}.diff"]
    assert "variable values: data DIFFER" in diff
    assert "v(x): 1 of 2 values differ, max abs difference 1" in diff
    assert "headers are identical (dimensions, variables and attributes match)" in diff

    assert run_main("--skip-netcdf-data", *trees) == 1  # still a difference: only the detail is skipped
    logs = read_logs(log_dir)
    assert "NetCDF variable values: not compared (--skip-netcdf-data)" in logs["summary.log"]
    assert "data DIFFER" not in logs["summary.log"]
    assert "variable values" not in logs[f"{CYCLE}.diff"]
    assert "the files differ elsewhere, e.g. in the data values" in logs[f"{CYCLE}.diff"]


@need_netcdf
@need_netcdf4
def test_main_netcdf_values_do_not_depend_on_jobs(trees, run_main, log_dir):
    """The netCDF library is used by one thread at a time; many files at once must still work."""
    for i in range(12):
        make_nc(trees[0], f"{CYCLE_DIR}/f{i:02d}.nc", second=2)
        make_nc(trees[1], f"{CYCLE_DIR}/f{i:02d}.nc", second=2 + (i % 3))
    assert run_main("-j", 1, *trees) == 1
    serial = read_logs(log_dir)
    assert run_main("-j", 6, *trees) == 1
    assert read_logs(log_dir) == serial


# -----------------------------------------------------------------------------
# GRIB2 record values (compare_grib2)
# -----------------------------------------------------------------------------

def grib2_message(values, ni=4, category=0, number=0, level=2, nbits=16):
    """One GRIB2 message (a lat/lon grid, simple packing) as bytes; None in values marks an undefined point.

    Written by hand so that the tests need no GRIB2 data files. nbits (16 or 32) changes how the
    values are packed, and so the bytes, but not the values they decode to (two decimal places).
    """
    nj = len(values) // ni
    assert ni * nj == len(values)
    present = [v for v in values if v is not None]
    scale = 100  # decimal scale factor D=2
    packed = [round((v - min(present)) * scale) for v in present]
    section1 = struct.pack(">IBHHBBBHBBBBBBB", 21, 1, 7, 0, 2, 1, 1, 2021, 12, 20, 18, 0, 0, 0, 1)
    section3 = struct.pack(">IBBIBBH", 72, 3, 0, ni * nj, 0, 0, 0)
    section3 += struct.pack(">BBIBIBIIIIIiiBiiIIB", 6, 0, 0, 0, 0, 0, 0, ni, nj, 0, 0xFFFFFFFF, 0, 0, 48, 0, 0, 1000000, 1000000, 0)
    section4 = struct.pack(">IBHH", 34, 4, 0, 0)
    section4 += struct.pack(">BBBBBHBBiBBiBBi", category, number, 2, 0, 0, 0, 0, 1, 0, 103, 0, level, 255, 0, 0)
    section5 = struct.pack(">IBIHfhhBB", 21, 5, len(present), 0, min(present) * scale, 0, 2, nbits, 0)
    if None in values:
        bits = "".join("0" if v is None else "1" for v in values)
        bits += "0" * (-len(bits) % 8)
        bitmap = bytes(int(bits[i:i + 8], 2) for i in range(0, len(bits), 8))
        section6 = struct.pack(">IBB", 6 + len(bitmap), 6, 0) + bitmap
    else:
        section6 = struct.pack(">IBB", 6, 6, 255)
    data = b"".join(struct.pack(">H" if nbits == 16 else ">I", x) for x in packed)
    section7 = struct.pack(">IB", 5 + len(data), 7) + data
    body = section1 + section3 + section4 + section5 + section6 + section7 + b"7777"
    return b"GRIB" + struct.pack(">HBBQ", 0, 0, 2, 16 + len(body)) + body


TEMPERATURE = (1, 2, 3, 4, 5, 6, 7, 8)
WIND = (10.5, 11, 12, None, 14, 15, 16, 17)


def temperature(values=TEMPERATURE, **kwargs):
    return grib2_message(list(values), category=0, number=0, level=2, **kwargs)


def wind(values=WIND, **kwargs):
    return grib2_message(list(values), category=2, number=2, level=10, **kwargs)


def grib2_data_of(trees, data1, data2):
    """Write g.grb2 in each tree and return compare_grib2's result."""
    write(trees[0], "g.grb2", data1)
    write(trees[1], "g.grb2", data2)
    return compare_comroot.compare_grib2(str(trees[0] / "g.grb2"), str(trees[1] / "g.grb2"))


def test_is_grib2(tmp_path):
    assert compare_comroot.is_grib2(str(write(tmp_path, "a", temperature())))
    assert not compare_comroot.is_grib2(str(write(tmp_path, "b", b"GRIB\0\0\0\1" + b"x" * 20)))  # edition 1
    assert not compare_comroot.is_grib2(str(write(tmp_path, "c", "plain text file")))
    assert not compare_comroot.is_grib2(str(write(tmp_path, "d", b"GRIB")))  # too short
    assert not compare_comroot.is_grib2(str(write(tmp_path, "e", b"")))


@need_wgrib2
def test_grib2_identical_copy_and_different_packing_of_equal_values(trees):
    both = temperature() + wind()
    assert grib2_data_of(trees, both, both) == ("identical", "")
    assert grib2_data_of(trees, both, temperature(nbits=32) + wind(nbits=32)) == ("identical", "")
    assert (trees[0] / "g.grb2").read_bytes() != (trees[1] / "g.grb2").read_bytes()


@need_wgrib2
def test_grib2_value_difference(trees):
    status, text = grib2_data_of(trees, temperature() + wind(), temperature((1, 2, 3, 4, 5, 6, 7, 8.5)) + wind())
    assert status == "differ"
    assert "1 of 2 records differ:" in text
    assert "#1 d=2021122018:TMP:2 m above ground:anl: 1 of 8 values differ, max abs difference 0.5" in text
    assert "UGRD" not in text


@need_wgrib2
@pytest.mark.parametrize("n, shown, extra", [(20, 20, 0), (25, 20, 5)])
def test_grib2_detail_is_capped(trees, n, shown, extra):
    def levels(values):
        return b"".join(grib2_message(list(values), category=0, number=0, level=level) for level in range(1, n + 1))

    status, text = grib2_data_of(trees, levels(TEMPERATURE), levels((1, 2, 3, 4, 5, 6, 7, 8.5)))
    assert status == "differ"
    lines = text.splitlines()
    assert lines[0] == f"{n} of {n} records differ:"
    assert sum("values differ" in line for line in lines) == shown
    if extra:
        assert lines[-1].startswith(f"... and {extra} additional;") and "g2cmp.sh" in lines[-1]
    else:
        assert "additional" not in text


@need_wgrib2
def test_grib2_undefined_points(trees):
    status, text = grib2_data_of(trees, temperature() + wind(), temperature() + wind((10.5, 11, 12, 13, 14, 15, 16, 17)))
    assert status == "differ"
    assert "#2 d=2021122018:UGRD:10 m above ground:anl: 1 of 8 values differ, 1 defined in only one file" in text
    assert "max abs difference" not in text  # the only difference is a point that is undefined in one file


@need_wgrib2
def test_grib2_records_in_only_one_file(trees):
    extra = grib2_message([1, 2, 3, 4], category=0, number=1, level=2)
    status, text = grib2_data_of(trees, temperature() + wind(), temperature() + extra + wind())
    assert status == "differ"
    assert "1 of 3 records differ:" in text
    assert "#2 d=2021122018:VTMP:2 m above ground:anl: only in file 2" in text
    status, text = grib2_data_of(trees, temperature() + wind(), temperature())
    assert "#2 d=2021122018:UGRD:10 m above ground:anl: only in file 1" in text


@need_wgrib2
def test_grib2_values_are_still_compared_after_an_unmatched_record(trees):
    """Records are matched by descriptor, so an inserted record must not hide a later difference."""
    extra = grib2_message([1, 2, 3, 4], category=0, number=1, level=2)
    changed = wind((10.5, 11, 12, None, 14, 15, 16, 20))
    status, text = grib2_data_of(trees, temperature() + wind(), temperature() + extra + changed)
    assert "2 of 3 records differ:" in text
    assert "#2/3 d=2021122018:UGRD:10 m above ground:anl: 1 of 8 values differ, max abs difference 3" in text


@need_wgrib2
def test_grib2_reordered_records_are_reported(trees):
    status, text = grib2_data_of(trees, temperature() + wind(), wind() + temperature())
    assert status == "differ"
    assert "only in file" in text


@need_wgrib2
def test_grib2_different_number_of_points(trees):
    status, text = grib2_data_of(trees, temperature() + wind(), temperature() + wind((10.5, 11, 12, 13), ni=2))
    assert status == "differ"
    assert "number of points differs, 8 vs 4" in text


@need_wgrib2
def test_grib2_unreadable_files_are_unavailable(trees):
    status, text = grib2_data_of(trees, temperature(), temperature()[:100])  # truncated
    assert status == "unavailable"
    assert "wgrib2 failed on" in text and "bad grib file" in text
    status, text = grib2_data_of(trees, temperature(), b"GRIB\0\0\0\2" + b"x" * 20)
    assert status == "unavailable"
    assert "wgrib2 failed on" in text


def test_grib2_without_wgrib2_is_unavailable(trees, monkeypatch):
    monkeypatch.setenv("WGRIB2", str(trees[0] / "no_such_wgrib2"))
    write(trees[0], "g.grb2", temperature())
    status, text = compare_comroot.compare_grib2(str(trees[0] / "g.grb2"), str(trees[0] / "g.grb2"))
    assert status == "unavailable"
    assert "wgrib2 not found" in text


@need_wgrib2
def test_grib2_without_numpy_is_unavailable(trees, monkeypatch):
    monkeypatch.setitem(sys.modules, "numpy", None)  # makes "import numpy" fail
    status, text = grib2_data_of(trees, temperature(), temperature())
    assert status == "unavailable"
    assert "numpy was not found" in text


def test_compare_file_grib2_data_can_be_skipped(trees):
    write(trees[0], "g.grb2", temperature())
    write(trees[1], "g.grb2", temperature((1, 2, 3, 4, 5, 6, 7, 9)))
    result = compare(trees, "g.grb2")
    assert result.grib2 and result.detail is not None  # detail is "unavailable" if wgrib2 is missing
    skipped = compare(trees, "g.grb2", grib2_data=False)
    assert skipped.outcome == "differ"
    assert not skipped.grib2 and skipped.detail is None


@need_wgrib2
def test_main_reports_grib2_values_and_flag_skips_them(trees, run_main, log_dir):
    write(trees[0], f"{CYCLE_DIR}/atm.grb2", temperature() + wind())
    write(trees[1], f"{CYCLE_DIR}/atm.grb2", temperature((1, 2, 3, 4, 5, 6, 7, 8.5)) + wind())

    assert run_main(*trees) == 1
    logs = read_logs(log_dir)
    assert "GRIB2 record values: compared" in logs["summary.log"]
    assert f"{CYCLE_DIR}/atm.grb2  [checksum differs, records DIFFER]" in logs["summary.log"]
    diff = logs[f"{CYCLE}.diff"]
    assert "record values: records DIFFER" in diff
    assert "TMP:2 m above ground:anl: 1 of 8 values differ, max abs difference 0.5" in diff
    assert "GRIB2, wgrib2 comparison of the records' values: 1" in diff
    assert "Not diffable (other binary): 0" in diff

    assert run_main("--skip-grib2-data", *trees) == 1  # still a difference: only the detail is skipped
    logs = read_logs(log_dir)
    assert "GRIB2 record values: not compared (--skip-grib2-data)" in logs["summary.log"]
    assert "records DIFFER" not in logs["summary.log"]
    assert "Not diffable (other binary): 1" in logs[f"{CYCLE}.diff"]


@need_wgrib2
def test_main_grib2_values_do_not_depend_on_jobs(trees, run_main, log_dir):
    for i in range(10):
        write(trees[0], f"{CYCLE_DIR}/f{i:02d}.grb2", temperature() + wind())
        write(trees[1], f"{CYCLE_DIR}/f{i:02d}.grb2", temperature((1, 2, 3, 4, 5, 6, 7, 8 + i % 3)) + wind())
    assert run_main("-j", 1, *trees) == 1
    serial = read_logs(log_dir)
    assert run_main("-j", 6, *trees) == 1
    assert read_logs(log_dir) == serial


def test_compare_record_nan_and_undefined_points():
    """GRIB2 files written with the packings in these tests cannot hold NaN, so test the comparison directly."""
    np = pytest.importorskip("numpy")
    undefined = 9.999e20
    values = np.array([1, np.nan, 3, undefined], dtype=">f4")
    assert compare_comroot.compare_record("r", values, values.copy(), np) is None  # NaN == NaN, undefined == undefined
    other = np.array([1, 2, 3, undefined], dtype=">f4")
    assert compare_comroot.compare_record("r", values, other, np) == "r: 1 of 4 values differ, 1 NaN/Inf mismatches"
    other = np.array([1, np.nan, 3.5, undefined], dtype=">f4")
    assert compare_comroot.compare_record("r", values, other, np) == "r: 1 of 4 values differ, max abs difference 0.5"
    other = np.array([1, np.nan, 3, 4], dtype=">f4")
    assert compare_comroot.compare_record("r", values, other, np) == "r: 1 of 4 values differ, 1 defined in only one file"


@pytest.fixture
def fake_wgrib2(tmp_path, monkeypatch):
    """A stand-in for wgrib2 that logs its arguments and reports one record of two values.

    Lets the tests check how wgrib2 is called without needing wgrib2 itself. Returns a function that
    gives the arguments (after the file name) of every call so far, one string per call.
    """
    log = tmp_path / "wgrib2_calls.log"
    script = tmp_path / "fake_wgrib2"
    script.write_text(f"#!{sys.executable}\n"
                      "import struct, sys\n"
                      f"open({str(log)!r}, 'a').write(' '.join(sys.argv[2:]) + '\\n')\n"
                      "if '-s' in sys.argv:\n"
                      "    print('1:0:d=2021122018:TMP:2 m above ground:anl:')\n"
                      "else:\n"
                      "    sys.stdout.buffer.write(struct.pack('>I', 8) + struct.pack('>2f', 1, 2) + struct.pack('>I', 8))\n")
    script.chmod(0o755)
    monkeypatch.setenv("WGRIB2", str(script))
    return lambda: log.read_text().splitlines() if log.exists() else []


def test_grib2_every_wgrib2_call_is_limited_to_the_requested_threads(trees, fake_wgrib2):
    write(trees[0], "g.grb2", temperature())
    write(trees[1], "g.grb2", temperature())
    paths = (str(trees[0] / "g.grb2"), str(trees[1] / "g.grb2"))
    assert compare_comroot.compare_grib2(*paths, 3) == ("identical", "")
    calls = fake_wgrib2()
    assert len(calls) == 4  # an inventory and a decoding call for each file
    assert all("-ncpu 3 " in call for call in calls)


def test_grib2_defaults_to_one_thread_per_wgrib2_process(trees, fake_wgrib2):
    write(trees[0], "g.grb2", temperature())
    assert compare_comroot.compare_grib2(str(trees[0] / "g.grb2"), str(trees[0] / "g.grb2")) == ("identical", "")
    assert fake_wgrib2() and all("-ncpu 1 " in call for call in fake_wgrib2())


def test_main_wgrib2_threads_option(trees, run_main, log_dir, fake_wgrib2):
    write(trees[0], f"{CYCLE_DIR}/atm.grb2", temperature())
    write(trees[1], f"{CYCLE_DIR}/atm.grb2", temperature(nbits=32))  # different bytes, so the detail step runs

    assert run_main(*trees) == 1
    assert "GRIB2 record values: compared (wgrib2 threads per process: 1)" in read_logs(log_dir)["summary.log"]
    assert fake_wgrib2() and all("-ncpu 1 " in call for call in fake_wgrib2())

    n_calls = len(fake_wgrib2())
    assert run_main("--wgrib2-threads", 2, *trees) == 1
    assert "wgrib2 threads per process: 2" in read_logs(log_dir)["summary.log"]
    new_calls = fake_wgrib2()[n_calls:]
    assert new_calls and all("-ncpu 2 " in call for call in new_calls)


@pytest.mark.parametrize("threads", ["0", "-1"])
def test_main_rejects_bad_wgrib2_threads(trees, run_main, threads):
    with pytest.raises(SystemExit, match="--wgrib2-threads must be at least 1"):
        run_main("--wgrib2-threads", threads, *trees)


def test_main_unexpected_error_in_a_worker_stops_the_run(trees, run_main, log_dir, monkeypatch):
    """The patch reaches the workers because the tests fork them (see run_main)."""
    def boom(path):
        raise RuntimeError("boom")
    monkeypatch.setattr(compare_comroot, "checksum", boom)
    for tree in trees:
        write(tree, f"{CYCLE_DIR}/a.dat", "same")
    with pytest.raises(RuntimeError, match="boom"):
        run_main(*trees)
    assert not (log_dir / "summary.log").exists()  # no report is written for a run that did not finish


def test_grib2_wgrib2_that_cannot_be_run_is_unavailable_not_an_error(trees, monkeypatch):
    not_executable = write(trees[0], "wgrib2", "#!/bin/sh\n")  # exists, but is not executable
    monkeypatch.setenv("WGRIB2", str(not_executable))
    write(trees[0], "g.grb2", temperature())
    status, text = compare_comroot.compare_grib2(str(trees[0] / "g.grb2"), str(trees[0] / "g.grb2"))
    assert status == "unavailable"
    assert "could not run wgrib2" in text
