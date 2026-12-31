###############
Developer Tools
###############

Developers often need to show that a change does not alter the output of the workflow, or to find out exactly what it does alter. The scripts in ``$HOMEglobal/dev/test/`` compare the output of two experiments (typically a baseline run of ``develop`` and a run with your feature) and report whether they match.

.. note::
   These tools are developer utilities, not part of the production workflow. Except for ``compare_comroot.py``, they do not guarantee that every relevant file is compared. Pull requests that improve their coverage are welcome.

************************************************************
Choosing a Tool
************************************************************

.. list-table::
   :header-rows: 1
   :widths: 25 35 40

   * - Tool
     - Compares
     - Use it when
   * - ``compare_comroot.py``
     - Whole ``COMROOT/<pslot>`` trees, bit for bit
     - You need a definitive answer to "are these two runs identical?" and a report of what differs.
   * - ``diff_ROTDIR.sh``
     - Selected files in two cycle directories (text, GRIB2, NetCDF)
     - You want a quick, tolerant look at key outputs. Variables are compared with NCO and ``wgrib2``.
   * - ``diff_UFS_rundir.sh``
     - Two retained UFS model run directories
     - You are debugging the forecast model step itself (requires ``KEEPDATA=NO``).
   * - ``nccmp.sh``
     - Two NetCDF files
     - You need to compare a single pair of NetCDF files.
   * - ``g2cmp.sh``
     - Two GRIB2 files
     - You need to compare a single pair of GRIB2 files.
   * - ``f90nmlcmp.sh``
     - Two Fortran namelists
     - You want to see which namelist entries differ, ignoring ordering and formatting.

************************************************************
compare_comroot.py: bit-for-bit COMROOT comparison
************************************************************

``compare_comroot.py`` compares two ``COMROOT/<pslot>`` trees (for example two test runs, ``_t1`` and ``_t2``) and checks that their output is bit-for-bit identical. Files are compared by SHA-256 checksum rather than by value, so a difference of one bit is reported.

Requirements
============

* Python 3.11 or newer (the script uses ``hashlib.file_digest``).
* ``ncdump`` on the ``PATH`` (from a netCDF module) if you want header diffs of NetCDF files. Without it, differing NetCDF files are still reported, but their headers are marked "not compared".
* The ``netCDF4`` Python module (and ``numpy``) if you want the comparison of NetCDF variable values. Without it, that comparison is marked "not compared".
* ``wgrib2`` (and ``numpy``) if you want the comparison of GRIB2 record values. The script uses the executable named by ``$WGRIB2`` if that is set, and otherwise ``wgrib2`` from the ``PATH``; load the ``wgrib2`` module first. Without it, that comparison is marked "not compared". It was developed with ``wgrib2`` 3.8.0 and has not been tried with 2.0.8, the version pinned on WCOSS2.

Usage
=====

.. code-block:: console

   $HOMEglobal/dev/test/compare_comroot.py [-c YYYYMMDDHH] [-j JOBS] [--skip-netcdf-data] [--skip-grib2-data] [--wgrib2-threads N] /path/to/COMROOT/pslot_1 /path/to/COMROOT/pslot_2

.. list-table::
   :header-rows: 1
   :widths: 25 75

   * - Argument
     - Meaning
   * - ``tree1``, ``tree2``
     - The two ``COMROOT/<pslot>`` directories to compare.
   * - ``-c``, ``--cycle YYYYMMDDHH``
     - Compare only the files of this cycle (those under ``<run>.YYYYMMDD/HH/``). Default: all cycles.
   * - ``-j``, ``--jobs N``
     - Number of files to compare in parallel, each in its own worker process. Default: the number of CPUs available to the job, up to 8. The logs are identical regardless of ``N``. Workers are processes rather than threads because the netCDF library is not thread-safe; each starts fresh, which adds about half a second to every run.
   * - ``--skip-netcdf-data``
     - For differing NetCDF files, diff only the headers and do not compare the variables' values. Use it to save time when you only need to know *which* files differ.
   * - ``--skip-grib2-data``
     - For differing GRIB2 files, do not compare the records' values with ``wgrib2``. The files are still reported as differing.
   * - ``--wgrib2-threads N``
     - Number of OpenMP threads for each ``wgrib2`` process. Default: 1, whatever ``OMP_NUM_THREADS`` says. Files are already compared in parallel with ``-j``, and ``wgrib2``'s own default of one thread per CPU, multiplied by many processes at once, overloads the machine. In a test with 16 file pairs and ``-j 8`` on a 64-CPU node, one thread per process was about 4 times faster and used about 40 times less CPU time than the ``wgrib2`` default. Raise it only when comparing a few very large files with a small ``-j``.

The exit status is ``0`` if the trees are identical and ``1`` if they differ, so the script can be used in other scripts and CI jobs. Invalid arguments (a missing directory, a malformed cycle, ``--jobs`` below 1) stop the script with an error message, as do finding no files to compare (e.g. a mistyped cycle), a directory that cannot be listed and a symbolic link loop.

What is compared
================

Every file under each pslot is compared, **except**:

* the top-level ``logs/`` directory (a ``logs/`` directory deeper in the tree *is* compared), and
* files whose names end in ``.txt`` or ``.log``.

Archives and compressed files (``.tar``, ``.gz``, ...) are compared like any other file; for example ``foo.txt.gz`` is not ignored. Symbolic links are followed: a link to a file is checksummed by the file it points to, and the files under a linked directory are compared.

For each file the script does the following:

1. **File existence.** Files present in only one tree are listed.
2. **Content.** For every file present in both trees, the sizes are compared first (different sizes mean different content). If the sizes match, the SHA-256 checksums are compared.
3. **Diffs, for files that differ:**

   * NetCDF files (``.nc``, ``.nc4``): a diff of the ``ncdump -h`` headers (dimensions, variables and attributes), and a comparison of the values of every variable (skipped with ``--skip-netcdf-data``). For each variable that differs, the report gives the number of differing values, the total number of values and the largest absolute difference. Values are compared exactly, with NaN equal to NaN and -0.0 equal to 0.0, and are read in pieces so that large variables do not need to fit in memory. Variables present in only one file, and variables whose shapes differ, are reported too. If every value is equal, the files differ only in how they are stored (for example compression or chunking), and the report says so. Attributes are covered by the header diff.
   * GRIB2 files (recognized by their content, not their extension: they start with ``GRIB`` and are edition 2): a comparison of the values of every record, decoded by ``wgrib2`` (skipped with ``--skip-grib2-data``). Records are matched by their descriptor (date, variable, level, forecast time, ...) as shown by ``wgrib2 -s``, not by position, so a record that was added, removed or moved is reported without hiding differences in the others. For each matched record that differs, the report gives the number of differing values, the total number of values and the largest absolute difference. Points that are undefined (masked by a bitmap) in both files are equal; points undefined in only one file are counted separately. Values are compared exactly, and are read one record at a time, so files of any size can be compared. If every value is equal, the files differ only in how they are packed, and the report says so. GRIB edition 1 files are not examined further.
   * Text files (valid UTF-8 with no NUL bytes, judged by content rather than extension): a unified diff of the contents. Text files larger than 20 MB are not diffed.
   * Other binary files are listed as differing but not examined further.

A file that cannot be read (a broken symlink, a permission error) is reported as *unreadable* and counts as a difference. Any other unexpected error stops the run, because a validation tool must never skip a file silently.

Output
======

Progress messages go to stdout only. The report is written under ``$HOMEglobal/logs/comroot-compare/<pslot_1>_vs_<pslot_2>/`` (``$HOMEglobal`` if set, otherwise the root of the git checkout containing the script). The ``summary.log`` and ``.diff`` files of an earlier run in that directory are removed first:

.. list-table::
   :header-rows: 1
   :widths: 25 75

   * - File
     - Contents
   * - ``summary.log``
     - An overview table with one row per cycle (files only in tree 1, only in tree 2, content differs, unreadable), then for each cycle the list of files that exist in only one tree and the differing files grouped by extension. The same text is printed to stdout. It ends with ``RESULT: trees are bit-for-bit IDENTICAL`` or ``RESULT: trees DIFFER``.
   * - ``<YYYYMMDDHH>.diff``
     - One file per cycle: that cycle's summary, the number of differing files and how many are diffable, then the diffs, grouped by extension. For a NetCDF file, the header diff is followed by the variable value comparison. For a GRIB2 file, the record value comparison. Each value comparison lists at most 20 differing variables or records; the rest are counted in a final "and N additional" line that points to ``nccmp.sh`` or ``g2cmp.sh`` for the full list.
   * - ``no_cycle.diff``
     - The same for files that are not inside any ``<run>.YYYYMMDD/HH/`` directory.

Example
=======

.. code-block:: console

   $ compare_comroot.py -j 8 $COMROOT/C48_ATM_t1 $COMROOT/C48_ATM_t2
   ...
     Cycle       Only in 1  Only in 2   Content differs  Unreadable
     2021122018          0          0                 2           0  DIFFER
   ...
   RESULT: trees DIFFER
   Logs written to /path/to/global-workflow/logs/comroot-compare/C48_ATM_t1_vs_C48_ATM_t2

   $ less /path/to/global-workflow/logs/comroot-compare/C48_ATM_t1_vs_C48_ATM_t2/2021122018.diff

Testing
=======

The script has unit tests in ``dev/ci/scripts/unittests/test_compare_comroot.py``, which run as part of the ``ci_unit_tests`` GitHub workflow. To run them locally:

.. code-block:: console

   cd $HOMEglobal/dev/ci/scripts/unittests
   pytest -v test_compare_comroot.py

Tests that use NetCDF files need ``ncdump`` and ``ncgen`` on the ``PATH`` (and the ``netCDF4`` module), and tests that use GRIB2 files need ``wgrib2``. Each group is skipped when its tools are missing. The GitHub workflow installs the NetCDF tools but has no ``wgrib2``, so the GRIB2 tests only run where ``wgrib2`` is available, such as the HPC machines. The test GRIB2 files are generated by the test code itself, so no data files are needed.

************************************************************
nccmp.sh: compare two NetCDF files
************************************************************

.. code-block:: console

   $HOMEglobal/dev/test/nccmp.sh file1.nc file2.nc

The script loads the run modules and the ``nccmp`` module (version ``$nccmp_ver``, default ``1.9.0.1``) and runs ``nccmp`` to compare the data values of the two files, continuing after the first difference so that all of them are reported. See ``nccmp --help`` for the exact options used.

The last line of output is the exit status of ``nccmp``: ``0`` if the files are identical, ``1`` if they differ and ``2`` for an error. The script itself always exits with status ``0``, so check the printed value rather than ``$?`` when using it in another script.

************************************************************
g2cmp.sh: compare two GRIB2 files
************************************************************

.. code-block:: console

   $HOMEglobal/dev/test/g2cmp.sh file1.grib2 file2.grib2

The script loads the run modules, then uses ``wgrib2`` to compute the correlation and RMS difference between each pair of records. **Only records whose correlation is not exactly 1 are printed**, so no output means that no differences were found.

* The two files must contain the same fields in the same order.
* The exit status is that of ``grep``, which is the reverse of what you may expect: ``1`` (nothing printed) when all records match and ``0`` when some are listed.
* A correlation of 1 does not prove that two fields are identical. A constant offset or a scale factor leaves the correlation unchanged, so differences of that kind can go unreported. Use ``compare_comroot.py`` when you need an exact answer: it compares the decoded values of every record and reports the number of differing values and the largest difference.

************************************************************
f90nmlcmp.sh: compare two namelists
************************************************************

.. code-block:: console

   $HOMEglobal/dev/test/f90nmlcmp.sh namelist1 namelist2

The script runs ``dev/ush/compare_f90nml.py`` twice, once in each direction, so that entries present in only one of the files are reported whichever file they are in.

************************************************************
diff_ROTDIR.sh and diff_UFS_rundir.sh
************************************************************

These older scripts compare selected output files rather than whole trees: text files with ``diff``, GRIB2 files with ``wgrib2`` correlation, and NetCDF files by differencing with NCO and checking that every non-coordinate variable is zero. They are run from ``dev/test/``:

.. code-block:: console

   cd $HOMEglobal/dev/test
   ./diff_ROTDIR.sh dirA dirB                       # two cycle directories (.../gfs.YYYYMMDD/HH)
   ./diff_ROTDIR.sh comroot cdate expA expB         # or: ROTDIR root, YYYYMMDDHH, and two PSLOTs
   ./diff_UFS_rundir.sh dirA dirB                   # two retained UFS run directories

File lists are built by globbing the first experiment's directory, so files that exist only in the second are skipped; use ``compare_comroot.py`` to find those. Variables named in ``dev/test/coordinates.lst`` are ignored in NetCDF comparisons, because coordinate variables are not differenced and would otherwise always look non-zero. The two experiments must be for the same cycle and use the same settings, or there is no chance of them matching.

For example output of these scripts, see ``dev/test/README.md``.

************************************************************
Related Documentation
************************************************************

* :doc:`testing` - the CTest framework, which validates job output against baseline runs
* :doc:`development` - contributing guidelines
