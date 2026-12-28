#!/usr/bin/env bash
# Download RCAEval (735 failures injected into three real microservice systems) and check it.
#
#   Pham et al., "RCAEval: A Benchmark for Root Cause Analysis of Microservice Systems with
#   Telemetry Data", zenodo.org/records/14590730, CC BY 4.0. 5.2 GB; never committed.
#
# Safe to run again: finished files are kept, partial ones resume.
set -u
cd "$(dirname "$0")" && mkdir -p data && cd data || exit 1

FILES="
47cce26ed24140e8974e68f9db2a5e9c RE1-OB.zip
d2b15cbd3bb3cf6ec5f3cc65f7fac225 RE1-SS.zip
48a26925ce47fd4bcfbedbae4f31475b RE1-TT.zip
96947589084348f9d12cba370313458e RE3-OB.zip
467964eddb2a4fef4d6486c4679e749b RE3-SS.zip
ae1eb5906fb4d13a16a6a5e58faaf30b RE3-TT.zip
bd747a8fc7c5be00c613e13fbf9dd74b RE2-SS.zip
b9e23f8842c404b396ffd2becff15de4 RE2-OB.zip
a7fbcd1ada406067dcc50771ae398408 RE2-TT.zip
"

get() {
  local want=$1 name=$2 have
  if [ ! -f "$name" ]; then
    curl -sSfL --retry 5 --retry-delay 5 -C - -o "$name.part" \
      "https://zenodo.org/records/14590730/files/$name?download=1" || { echo "FAILED $name"; return 1; }
    have=$(md5sum "$name.part" | cut -d' ' -f1)
    if [ "$have" != "$want" ]; then echo "BAD CHECKSUM $name ($have)"; return 1; fi
    mv "$name.part" "$name"
  fi
  echo "ok $name"
}

# Two at a time: quick, without leaning on a public archive.
export -f get
echo "$FILES" | grep . | xargs -P 2 -L 1 bash -c 'get "$0" "$1"'
