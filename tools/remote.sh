#!/usr/bin/env bash
# Run the suites or the benchmark guard on another Linux machine, over SSH.
#
#   tools/remote.sh HOST verify            every suite, both Python builds
#   tools/remote.sh HOST verify routing    only these suites
#   tools/remote.sh HOST guard             the hot paths against the last release
#
# A second opinion from real Linux, on whatever hardware HOST is: macOS runs
# Linux only inside Docker's VM, and CI runners are too noisy to benchmark on.
#
# Nothing is compiled there. The wheels are built here, by cibuildwheel in
# Docker, for HOST's architecture, and installed into venvs on HOST made by
# uv, on exactly the Python versions the Makefile pins, so numbers compare with
# the ones here as ratios. HOST needs uv and, for `guard`, oha on its PATH or
# in ~/.local/bin; nothing else, and no root.
#
# The repository is copied without `python/`, so a suite can only import the
# installed wheel, as CI's wheel check does. Services (Redis, PostgreSQL, ...)
# are not started there: their suites print SKIP. WHEELS=dir reuses wheels
# already built for this commit.
set -euo pipefail

HOST=${1:?usage: tools/remote.sh HOST verify|guard [suites...]}
WHAT=${2:?usage: tools/remote.sh HOST verify|guard [suites...]}
shift 2

ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT"
# The interpreters the Makefile measures on, so a ratio here means the same.
FT_PY=$(sed -n 's/^FT_PY *:= *//p' Makefile)
GIL_PY=${FT_PY%+freethreaded}
REMOTE_DIR=oxbrook-remote
SSH=(ssh -o BatchMode=yes "$HOST")
RUN='export PATH="$HOME/.local/bin:$PATH"; cd '"$REMOTE_DIR"

arch=$("${SSH[@]}" uname -m)
commit=$(git rev-parse --short HEAD)$(git diff --quiet HEAD -- src python Cargo.toml pyproject.toml || echo -dirty)

if [[ -z "${WHEELS:-}" ]]; then
    WHEELS="wheelhouse/remote-$arch-$commit"
    if [[ ! -d "$WHEELS" || "$commit" == *-dirty ]]; then
        echo "== building $arch wheels for $commit"
        rm -rf "$WHEELS"
        PATH="$HOME/.docker/bin:$PATH" \
        CIBW_BUILD="cp314-manylinux_$arch cp314t-manylinux_$arch" \
        CIBW_ARCHS_LINUX="$arch" CIBW_TEST_SKIP="*" \
            uvx cibuildwheel --platform linux --output-dir "$WHEELS" > "$WHEELS.log" 2>&1 \
            || { tail -30 "$WHEELS.log"; exit 1; }
    fi
fi

echo "== copying to $HOST:$REMOTE_DIR"
rsync -a --delete \
    --exclude '/.git' --exclude '/.venv*' --exclude '/target*' --exclude '/site' \
    --exclude '/htmlcov' --exclude '/wheelhouse' --exclude '/dist' --exclude '/docs' \
    --exclude '/python' --exclude '/CLAUDE.md' --exclude '/.claude' --exclude '*.profraw' \
    --exclude '/bench/results' --exclude '__pycache__' --exclude '.DS_Store' \
    ./ "$HOST:$REMOTE_DIR/"
rsync -a --delete "$WHEELS/" "$HOST:$REMOTE_DIR/wheels/"

# Both venvs, the wheel for each, and the test dependencies. `--reinstall` so a
# rebuilt wheel with the same version replaces the last one. firebase-admin is
# left out: it needs grpcio, which publishes no free-threaded wheel and would
# be compiled, and its suite needs the emulators, which are not run there.
"${SSH[@]}" "$RUN"' && set -e
for pair in ".venv '"$FT_PY"' cp314t" ".venv-gil '"$GIL_PY"' cp314-cp314-"; do
    set -- $pair
    [ -x "$1/bin/python" ] || uv venv -q --python "$2" "$1"
    deps=$(python3 -c "import tomllib;print(\" \".join(d for d in tomllib.load(open(\"pyproject.toml\",\"rb\"))[\"project\"][\"optional-dependencies\"][\"test\"] if not d.startswith(\"firebase\")))")
    uv pip install -q --python "$1/bin/python" $deps
    uv pip install -q --python "$1/bin/python" --reinstall --no-deps wheels/*$3*.whl
    uv pip install -q --python "$1/bin/python" pydantic
    "$1/bin/python" -c "import oxbrook, sys; print(\"  \", sys.version.split()[0], \"free-threaded\" if not sys._is_gil_enabled() else \"gil\", \"oxbrook\", oxbrook.__version__, oxbrook.__file__.split(\"/site-packages/\")[0])"
done'

case "$WHAT" in
verify)
    # Both builds run whatever the first one finds, so one report covers both.
    failed=0
    for venv in .venv .venv-gil; do
        echo "== suites, $venv"
        "${SSH[@]}" "$RUN && $venv/bin/python tests/run.py --timeout 600 $*" || failed=1
    done
    exit $failed
    ;;
guard)
    base=${BASE:-$(git describe --tags --abbrev=0 --match 'v*' HEAD^ | sed 's/^v//')}
    echo "== guard against $base"
    "${SSH[@]}" "$RUN"' && set -e
        [ -x .venv-base-'"$base"'/bin/python ] || uv venv -q --python "'"$FT_PY"'" .venv-base-'"$base"'
        uv pip install -q --python .venv-base-'"$base"'/bin/python "oxbrook=='"$base"'"
        .venv/bin/python bench/guard.py --base .venv-base-'"$base"'/bin/python '"$*"
    ;;
*)
    echo "unknown action $WHAT: verify or guard" >&2
    exit 2
    ;;
esac
