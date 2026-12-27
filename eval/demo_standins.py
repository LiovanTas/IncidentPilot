"""Build stand-in demo replays for the curated real-world incidents, without an API key.

Placeholders until real ones are recorded with `incidentpilot demo-record`, which overwrites
them. Everything here runs for real -- the alert is normalized, the commit window is
correlated and ranked, and every tool the agent calls reads the actual repository -- except
the model: its reasoning and choices are scripted below, written knowing the answer.

So a stand-in shows what an investigation looks like, not how well the agent does. Every
recording says so: its model is labelled SCRIPTED STAND-IN, which the page shows on the
replay chip, the run footer, the Slack brief and the known-answer box, and it carries no
cost or token usage.

Each investigation reads every commit on the shortlist before it decides, and every
ruled-out reason below was checked against that commit's actual change.

    py -3.13 eval/demo_standins.py            # all curated real-world incidents
    py -3.13 eval/demo_standins.py RW-go-05   # just one
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from incidentpilot.agent import DiagnosisAgent  # noqa: E402
from incidentpilot.demo import runs as runs_mod  # noqa: E402
from incidentpilot.demo import scenarios as scenario_mod  # noqa: E402
from incidentpilot.demo.workspace import Pilots, repo_available  # noqa: E402

STAND_IN_MODEL = "claude-sonnet-5 (SCRIPTED STAND-IN)"
RECORDED_AT = "2026-12-27T12:00:00+00:00"


def step(thinking: str | None, tool: str, **args) -> tuple[str | None, str, dict]:
    return thinking, tool, args


# Per incident:
#   turns    what the model "thinks" each turn, then the one tool it calls
#   sweep    one turn that reads the rest of the shortlist in parallel, inserted after
#            `after` turns (default: after all of them), with a reason for ruling out each
#   verdict  the diagnosis it submits; ruled_out is extended with the sweep's reasons
# Short SHAs are resolved by the tools exactly as the model's would be.
SCRIPTS: dict[str, dict] = {
    "RW-moby-03": {
        "turns": [
            step("Case-insensitive filesystems are the default on macOS and Windows. Breakage "
                 "that only shows up there usually means two paths that differ only by case. "
                 "The ranker's top pick fixes a flaky test; reading it first.",
                 "get_commit_diff", sha="6d974ec19d"),
            step("One added line in a test. Nothing adds or renames a path, so it can't "
                 "collide with anything. Ruled out. I want a commit that creates a new "
                 "top-level path: #9 is a placeholder for a version package.",
                 "get_commit_diff", sha="d5cd032a86"),
            step("It creates a top-level version/ directory. Checking whether the repo already "
                 "has something named VERSION at the root.",
                 "get_file_history", path="VERSION", limit=3),
        ],
        "sweep": {
            "note": "There is a VERSION file at the root, so version/ collides with it. Reading "
                    "the rest of the shortlist to make sure nothing else adds a clashing path.",
            "commits": [
                ("139d1e13e2", "vendored libnetwork update; edits existing files, adds none"),
                ("853f2e9952", "renames one Windows helper function; no new path"),
                ("2a5f04dcc9", "two lines in one integration test"),
                ("2af5034ce8", "Windows test changes and one error message; adds no new paths"),
                ("25682577c9", "moves inspect types into api/types; no new path clashes by case"),
                ("1b9a08e719", "daemon network-settings fix for inspect; no new path clashes by case"),
                ("3e7db73b99", "--cluster-advertise interface support; no new path clashes by case"),
                ("6d9bb99c97", "returns a pointer instead of a value in the daemon; no new path"),
                ("4f6f00e191", "/etc/hosts handling in the daemon; no new path clashes by case"),
                ("5f6d27ceba", "shortens one daemon helper; no new path"),
            ],
        },
        "verdict": {
            "root_cause": "d5cd032a86 adds a top-level version/ directory, and the repository "
                          "already has a VERSION file at its root. On a case-insensitive "
                          "filesystem those are the same name, so checkouts and builds collide.",
            "confidence": 0.86,
            "reasoning": "The symptom is specific to case-insensitive filesystems, which points "
                         "at a path collision rather than a logic bug. All twelve suspects were "
                         "read, and this is the only one that adds a path differing from an "
                         "existing one only by case.",
            "evidence": [
                "d5cd032a86 adds version/version_lib.go and moves autogen/dockerversion to version",
                "VERSION already exists at the repository root",
                "None of the other eleven suspects adds a path that clashes by case",
            ],
            "ruled_out": ["6d974ec19d: one added line in a flaky test"],
            "remediation": ["Revert d5cd032a86",
                            "Re-land the package under a name that doesn't clash with VERSION"],
        },
    },
    "RW-grafana-01": {
        "turns": [
            step("The report names goavro. Only one commit in the window brings goavro in, and "
                 "it is also the ranker's top pick. Reading it to see what it adds.",
                 "get_commit_diff", sha="413be3a6a0"),
            step("It vendors github.com/linkedin/goavro and golang/snappy and imports goavro "
                 "from pkg/extensions/main.go, so every Grafana build now compiles it. A strong "
                 "lead is not a check, though. Reading the runner-up.",
                 "get_commit_diff", sha="6f468c670a"),
        ],
        "sweep": {
            "note": "The runner-up is UI TypeScript. Reading the other six as well, in case "
                    "anything else touches Go dependencies or 32-bit code.",
            "commits": [
                ("047abc87c2", "UI-only TypeScript change"),
                ("ced13da889", "one TypeScript file in the InfluxDB config editor"),
                ("1d2a7a2c37", "installation docs only"),
                ("2a44cbd137", "a one-line frontend TypeScript change"),
                ("a533e00622", "Go, but only string escaping in the CloudWatch query builder; adds no dependency"),
                ("cbd81ffeb8", "documentation and CI config only"),
            ],
        },
        "verdict": {
            "root_cause": "413be3a6a0 vendors github.com/linkedin/goavro and imports it from "
                          "pkg/extensions/main.go, so every Grafana build now compiles goavro, "
                          "which does not build for 32-bit targets.",
            "confidence": 0.92,
            "reasoning": "The report names the library, and this is the only commit in the "
                         "window that adds it; the import in pkg/extensions puts it in every "
                         "build. All eight suspects were read: six of the others are frontend "
                         "TypeScript or docs, and the one Go change only touches string "
                         "escaping in the CloudWatch query builder.",
            "evidence": [
                "413be3a6a0 adds vendor/github.com/linkedin/goavro and an import in pkg/extensions/main.go",
                "go.mod gains the goavro requirement in the same commit",
                "No other suspect adds a Go dependency",
            ],
            "ruled_out": ["6f468c670a: one TypeScript UI component"],
            "remediation": ["Revert 413be3a6a0",
                            "Gate the goavro import behind a build tag that excludes 32-bit targets"],
        },
    },
    "RW-moby-01": {
        "turns": [
            step("The docker/cli formatting code renders whatever the engine API returns, so "
                 "I'm looking for a change to an API response, not to the CLI. #11 changes the "
                 "/info response; reading it first.",
                 "get_commit_diff", sha="5d2006256f"),
            step("#11 drops BridgeNfIptables and BridgeNfIp6tables from GET /info for API 1.49 "
                 "and up. The CLI's info output reads those fields. #3 also changes what the "
                 "API sends back; checking it too.",
                 "get_commit_diff", sha="230f178f8b"),
        ],
        "sweep": {
            "note": "That one only changes error text, and only for clients older than API 1.24. "
                    "Reading the rest of the list, the ranker's pick included, to make sure "
                    "nothing else changes what the API sends.",
            "commits": [
                ("4d35864c3d", "libnetwork fix for legacy container links; no API response changes"),
                ("5f9d99b4cc", "swarm integration test refactor"),
                ("ea6c76ee03", "skips part of one swarm integration test"),
                ("fab94808f5", "bumps the CLI version the integration tests run"),
                ("0c5e816638", "adds tracing to container create"),
                ("099d3ee008", "adds labels to a tracing span"),
                ("ae3a1ac602", "buildkit vendor bump; doesn't touch the API types"),
                ("126d4cf672", "how the Go client reads error responses, not the data the CLI formats"),
                ("cd89a35ea0", "runs CLI tests under cgroups v2; test setup only"),
                ("6c73266a71", "registry error messages on push and pull"),
            ],
        },
        "verdict": {
            "root_cause": "5d2006256f removes BridgeNfIptables and BridgeNfIp6tables from the "
                          "GET /info response for API 1.49 and up. docker/cli's info formatting "
                          "still reads them, so its output breaks against the new API version.",
            "confidence": 0.84,
            "reasoning": "A formatting failure in a separate client points at a change in the "
                         "data the engine sends. All twelve suspects were read. Only this one "
                         "removes fields from an API response; the closest alternative changes "
                         "error text for clients too old to be supported.",
            "evidence": [
                "5d2006256f omits two /info fields for API >= 1.49 (api/types/system/info.go)",
                "Older API versions keep returning them, so only new clients see the change",
                "The other suspects are tests, tracing, vendoring, networking or error handling",
            ],
            "ruled_out": ["230f178f8b: plain-text errors, only for clients older than API 1.24"],
            "remediation": ["Revert 5d2006256f",
                            "Update docker/cli to handle the missing fields, then re-land"],
        },
    },
    "RW-prometheus-01": {
        "turns": [
            step("The report says the build refuses to work on Mac OS X and pastes a go build "
                 "command with -ldflags. The ranker's top pick swaps the logging library, "
                 "which wouldn't change a linker command. #6 says it adds build flags; reading "
                 "that first.",
                 "get_commit_diff", sha="0e9e3e068d"),
            step("It adds -linkmode external and -extldflags '-static' with static leveldb and "
                 "snappy libraries. Apple's linker can't produce fully static binaries, which "
                 "fits 'refuses to build on Mac OS X'. Checking the only other build change in "
                 "the window.",
                 "get_commit_diff", sha="c7052ede27"),
        ],
        "sweep": {
            "note": "Tarball rules only. Reading the rest of the list to make sure nothing "
                    "else touches how Prometheus is built or linked.",
            "commits": [
                ("014c5ef176", "moves one flag definition in main.go"),
                ("1ceb25b701", "renames struct fields in the LevelDB storage; no build change"),
                ("aa5d251f8d", "switches logging to glog; no build or link change"),
                ("3b970c5133", "notification message templating; no build change"),
                ("acf91f38bd", "adds layered indexers in storage; no build change"),
                ("aaaf3367d6", "two missing imports"),
                ("a5141e4d0a", "storage config refactor; no build change"),
                ("0003027dce", "spacing in log messages"),
                ("972e856d9b", "removes a curation channel; no build change"),
            ],
        },
        "verdict": {
            "root_cause": "0e9e3e068d adds -linkmode external and -extldflags '-static' to the "
                          "build flags. macOS does not support fully static linking, so the "
                          "build fails there.",
            "confidence": 0.9,
            "reasoning": "The pasted command in the report carries the new ldflags, and this "
                         "is the only commit that changes them. All eleven suspects were read: "
                         "the other build change only adjusts tarball rules, and the rest are "
                         "Go code with no build or link change.",
            "evidence": [
                "Makefile.INCLUDE gains -linkmode external and -extldflags '-static ...'",
                "The failing command in the report uses those flags",
                "No other suspect changes build or link flags",
            ],
            "ruled_out": ["c7052ede27: tarball rule fixups only"],
            "remediation": ["Revert 0e9e3e068d",
                            "Apply the static flags only on Linux"],
        },
    },
    "RW-go-05": {
        "turns": [
            step("Failing only on big-endian machines and riscv64 points at code that has "
                 "assembly on amd64 and arm64 and a generic Go fallback elsewhere, where byte "
                 "order matters. The top pick adds exactly that kind of fallback; reading it.",
                 "get_commit_diff", sha="237715cf7c"),
            step("Its build tag lists s390x, loong64 and the mips family. riscv64 isn't on it, "
                 "so this file is never compiled there and can't explain that failure. #2 adds "
                 "a random generator, another common place for an assembly-versus-generic split.",
                 "get_commit_diff", sha="6382893890"),
        ],
        "sweep": {
            "note": "Assembly for amd64 and arm64, a generic implementation for every other "
                    "architecture. That fits. Reading the rest of the shortlist for anything "
                    "else with per-architecture or byte-order code.",
            "commits": [
                ("2551fffd2c", "wording of a panic message in slices"),
                ("1d187fd0be", "comment grammar fixes only"),
                ("0b90c7d445", "cmd/go module-fetch bookkeeping"),
                ("ee6b34797b", "a floating-point option for ARM, which isn't failing"),
                ("e6b154defb", "clarifies a compiler debug-info function; architecture-independent"),
                ("752379113b", "updates the race detector binary for ppc64le, a little-endian platform"),
                ("468bc94188", "reverts lock profiling; removes code rather than adding platform paths"),
                ("0709f1bb00", "compiler IR refactor; architecture-independent"),
                ("d33ad2d8f3", "a Windows-only syscall flag"),
                ("28a8896d57", "inlining of checkptr calls; architecture-independent"),
            ],
        },
        "verdict": {
            "root_cause": "6382893890 adds the ChaCha8 generator, with assembly for amd64 and "
                          "arm64 and a generic implementation everywhere else. The failures are "
                          "on exactly the platforms that use the generic path, and the "
                          "big-endian ones point to a byte-order bug in it.",
            "confidence": 0.8,
            "reasoning": "All twelve shortlisted commits were read. Two add a generic fallback "
                         "for architectures without assembly. The ranker's top pick is never "
                         "compiled on riscv64, so it can't explain the failure there; this one "
                         "runs on every failing platform.",
            "evidence": [
                "Failures only on big-endian platforms and riscv64, not amd64 or arm64",
                "6382893890 ships assembly for amd64 and arm64 and a generic fallback",
                "237715cf7c, the other fallback, has a build tag that leaves out riscv64",
            ],
            "ruled_out": ["237715cf7c: generic atomics, but not built for riscv64"],
            "remediation": ["Revert 6382893890",
                            "Add a big-endian builder run to the ChaCha8 tests before re-landing"],
        },
    },
    "RW-go-04": {
        "turns": [
            step("The panic says gotypesalias is not listed in godebugs.All. So something now "
                 "reports the gotypesalias setting, and the compiler's table doesn't know it. "
                 "#1, #2 and #3 all touch gotypesalias; reading #1 first.",
                 "get_commit_diff", sha="15cec430d7"),
            step("#1 flips the default in types2 but adds no godebug tracking. #3 says it "
                 "tracks non-default gotypesalias behaviour, which means reporting the setting "
                 "through the godebug package.",
                 "get_commit_diff", sha="c51f6c6257"),
        ],
        "sweep": {
            "note": "That reports the setting. Reading the rest of the list, #2 included, to "
                    "make sure nothing else does.",
            "commits": [
                ("cf760ce29c", "flips the go/types default and records it in the godebugs table, "
                               "but leaves the setting Opaque, so nothing reports it"),
                ("661f98141a", "skips three importer tests; test-only"),
                ("71d84ee7b4", "adds Unwrap to net.DNSError; not part of the compiler"),
            ],
        },
        "verdict": {
            "root_cause": "c51f6c6257 makes types2, which is compiled into the compiler, report "
                          "non-default gotypesalias uses through the godebug package. The panic "
                          "is godebug refusing a setting it can't find in godebugs.All, which "
                          "happens when this code runs against a table without the entry, as "
                          "in a bootstrap build.",
            "confidence": 0.82,
            "reasoning": "The panic message names the mechanism: a godebug setting looked up "
                         "in godebugs.All. All five suspects were read. Three touch "
                         "gotypesalias, but only this one starts reporting it through godebug; "
                         "the go/types flip leaves it Opaque.",
            "evidence": [
                "Panic: godebug: Value of name not listed in godebugs.All: gotypesalias",
                "c51f6c6257 adds gotypesalias tracking in types2 and go/types",
                "The same commit edits src/internal/godebugs/table.go",
            ],
            "ruled_out": ["15cec430d7: flips the default but adds no godebug tracking"],
            "remediation": ["Revert c51f6c6257",
                            "Re-land with the tracking guarded for bootstrap toolchains"],
        },
    },
    "RW-go-03": {
        "turns": [
            step("CockroachDB is network-heavy and runs on many cores, so a scheduler or "
                 "network-poller change is the likeliest cause of a benchmark failure. The top "
                 "pick speeds up empty map lookups; reading it to be sure.",
                 "get_commit_diff", sha="8a85a2e70a"),
            step("A shortcut for empty maps, nothing in the scheduler or the network path. #6 "
                 "changes how findRunnable polls the network; reading it.",
                 "get_commit_diff", sha="352dd2d932"),
            step("#6 lets only one P poll the network at a time. #3 also changes the runtime, "
                 "its lock implementation; checking it before deciding.",
                 "get_commit_diff", sha="7a177114df"),
        ],
        "sweep": {
            "note": "Reading the rest of the list for anything else in the scheduler or "
                    "network path before I commit to #6.",
            "commits": [
                ("7ce45a014c", "affects runtime tests only"),
                ("83b53527fa", "a switch instead of a map for net/http's default ports"),
                ("7d0cb2a2ad", "compiler constant folding for 128-bit multiplies"),
                ("95611c0eb4", "a type change inside sync.Once"),
                ("8af32240c6", "a compiler fix for range over arrays"),
                ("336626bac4", "a compiler fix for len() side effects"),
                ("04a9b16f3d", "an escape-analysis loop tweak"),
            ],
        },
        "verdict": {
            "root_cause": "352dd2d932 lets only one P poll the network at a time in "
                          "findRunnable. On a many-core, network-heavy server like CockroachDB, "
                          "other Ps can no longer pick up ready network work themselves, which "
                          "fits a benchmark that suddenly fails.",
            "confidence": 0.72,
            "reasoning": "The workload points at the scheduler's network path, and of the "
                         "ten suspects, all read, this is the only one that changes it. The "
                         "runtime lock change is possible, but it would show up across "
                         "benchmarks rather than in one network-bound one, so I'm less sure "
                         "than usual and say so.",
            "evidence": [
                "352dd2d932 adds sched.pollingNet so only one P does non-blocking netpoll",
                "CockroachDB is network-bound and runs on many cores",
                "No other suspect changes the scheduler or network poller",
            ],
            "ruled_out": ["8a85a2e70a: a fast path for empty map lookups; not scheduler or network code",
                          "7a177114df: lock implementation change; would not single out one network-bound benchmark"],
            "remediation": ["Revert 352dd2d932",
                            "Benchmark netpoll contention on many-core machines before re-landing"],
        },
    },
}


def _message(content: list) -> SimpleNamespace:
    return SimpleNamespace(content=content, stop_reason="tool_use", stop_details=None,
                           usage=SimpleNamespace(input_tokens=0, output_tokens=0,
                                                 cache_read_input_tokens=0,
                                                 cache_creation_input_tokens=0))


class _Stream:
    def __init__(self, message):
        self.message = message

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self.message


class ScriptedClient:
    """Stands in for the Anthropic client: returns the scripted turns in order, at roughly
    the pace of a real turn."""

    def __init__(self, turns: list[SimpleNamespace]):
        self.turns = list(turns)
        self.messages = SimpleNamespace(stream=self._stream)
        self.beta = self.messages

    def _stream(self, **_kwargs):
        message = self.turns.pop(0)
        thinking = sum(len(b.thinking) for b in message.content if b.type == "thinking")
        time.sleep(2.0 + thinking / 220)
        return _Stream(message)


def _turns(scenario, script: dict) -> list[SimpleNamespace]:
    b = SimpleNamespace
    plan = [([b(type="thinking", thinking=t)] if t else [], [(tool, args)])
            for t, tool, args in script["turns"]]
    sweep = script.get("sweep")
    if sweep:
        at = sweep.get("after", len(plan))
        plan.insert(at, ([b(type="thinking", thinking=sweep["note"])],
                         [("get_commit_diff", {"sha": sha}) for sha, _ in sweep["commits"]]))
    out = []
    for i, (blocks, calls) in enumerate(plan):
        tools = [b(type="tool_use", id=f"s{i}_{j}", name=name, input=args)
                 for j, (name, args) in enumerate(calls)]
        out.append(_message(blocks + tools))
    verdict = {
        "offending_sha": scenario.answer_sha, "runbook_ids": [],
        "rollback_command": f"git revert --no-edit {scenario.answer_sha[:10]}",
        "needs_human": False, **script["verdict"],
    }
    if sweep:
        verdict["ruled_out"] = list(verdict["ruled_out"]) + [
            f"{sha}: {why}" for sha, why in sweep["commits"]]
    out.append(_message([b(type="tool_use", id="final", name="submit_diagnosis", input=verdict)]))
    return out


def build(scenario, pilots: Pilots) -> Path:
    script = SCRIPTS[scenario.id]
    pilot = pilots.get(scenario.repo)
    agent = DiagnosisAgent(model="claude-sonnet-5", client=ScriptedClient(_turns(scenario, script)),
                           show_reasoning=True)
    agent._use_fallbacks = False
    pilot._agent = agent
    run = runs_mod.Run(scenario, "live")
    os.environ["ANTHROPIC_API_KEY"] = "scripted-stand-in"  # takes the live path; no request is made
    try:
        runs_mod.RunManager(pilots=pilots).execute_live(run)
    finally:
        os.environ.pop("ANTHROPIC_API_KEY", None)
        pilot._agent = None
    errors = [e["message"] for e in run.events if e["type"] == "error"]
    if errors:
        raise RuntimeError(errors[0])
    events = [e for e in run.events if e["type"] not in ("answer", "end")]
    for e in events:
        if e["type"] == "done":
            e.update(model=STAND_IN_MODEL, cost_usd=None, usage=None)
            for block in e.get("slack") or []:
                for item in block.get("elements") or []:
                    if isinstance(item.get("text"), str):
                        item["text"] = item["text"].replace("source: agent",
                                                            "source: scripted stand-in")
    path = runs_mod.recording_path(scenario.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schema": runs_mod.RECORDING_SCHEMA, "scenario": scenario.id,
        "recorded_at": RECORDED_AT, "model": STAND_IN_MODEL, "stand_in": True,
        "events": events,
    }, indent=1), encoding="utf-8")
    return path


def main(argv: list[str]) -> int:
    if os.environ.get("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY is set: record real replays instead, with "
              "`incidentpilot demo-record`.", file=sys.stderr)
        return 1
    os.environ["GIT_NO_LAZY_FETCH"] = "1"
    pilots = Pilots()
    chosen = [s for s in scenario_mod.load(None) if s.id in SCRIPTS and (not argv or s.id in argv)]
    for scenario in chosen:
        if not repo_available(scenario.repo):
            print(f"skip {scenario.id}: no local clone of {scenario.repo}", file=sys.stderr)
            continue
        assert "offending_sha" not in SCRIPTS[scenario.id]["verdict"], \
            "scripts take the answer from the scenario"
        path = build(scenario, pilots)
        print(f"{scenario.id:18} -> {path.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
