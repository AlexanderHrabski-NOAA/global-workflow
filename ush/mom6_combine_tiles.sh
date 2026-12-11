#! /usr/bin/env bash

################################################################################
## UNIX Script Documentation Block
## Script name:         mom6_combine_tiles.sh
## Script description:  Joins MOM6 files written with IO_LAYOUT > 1,1 (<file>.NNNN)
##                      into one file in COM using mppnccombine.
##                      Port of RTOFS_GLO ush/rtofs_combine_nc.sh.
##
## Usage: mom6_combine_tiles.sh <history|restart> <tile_base> <ntiles> <dest>
##   tile_base: path of the tiled file without the .NNNN suffix
##   ntiles:    expected tile count (IO_LAYOUT x * y)
##   dest:      final path in COM
################################################################################

set -x

mode=${1:?}
tile_base=${2:?}
ntiles=${3:?}
dest=${4:?}

# RTOFS flags: NETCDF4_CLASSIC for history; header pad + missing_value fill for restarts
case "${mode}" in
    history) combine_args=(-n4) ;;
    restart) combine_args=(-h 16384 -m) ;;
    *)
        echo "FATAL ERROR: unknown mode '${mode}', expected history|restart"
        exit 1
        ;;
esac

# mppnccombine silently writes a partial file if tiles are missing, so require the full set
shopt -s nullglob
tiles=("${tile_base}".[0-9][0-9][0-9][0-9])
shopt -u nullglob
if [[ ${#tiles[@]} -ne ${ntiles} ]]; then
    echo "FATAL ERROR: found ${#tiles[@]} of ${ntiles} tiles for '${tile_base}'"
    exit 2
fi

# Write straight into COM (as RTOFS does) to avoid a second full copy of large 8 km files.
# The temp name + mv keeps partial files out of sight: mppnccombine flushes gridded fields
# only at the end, which could otherwise trip rocoto's file-age dependencies.
tmp="${dest}.mppcombine"
log="${DATA}/mom6_combine.$(basename "${dest}").log"
rm -f "${tmp}" # mppnccombine refuses to overwrite
"${EXECglobal}/mppnccombine" "${combine_args[@]}" "${tmp}" "${tiles[@]}" > "${log}" 2>&1 && true
err=$?
# No err_exit here: inside run_mpmd it would scancel the whole job and hide the cause.
if [[ ${err} -ne 0 || ! -s "${tmp}" ]]; then
    echo "FATAL ERROR: mppnccombine failed (rc=${err}) for '${tile_base}'; see ${log}"
    cat "${log}"
    rm -f "${tmp}"
    exit 3
fi

mv "${tmp}" "${dest}" || {
    echo "FATAL ERROR: could not move '${tmp}' to '${dest}'"
    exit 4
}
echo "Combined ${ntiles} tiles of '${tile_base}' into '${dest}'"
