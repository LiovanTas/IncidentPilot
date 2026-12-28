# The fresh set: how its incidents were selected

Older golang/go reverts that the first set's cap left out, chosen by the rules in `build.py`. No agent had answered any of them, and nobody had read their alerts, when the rules were fixed. The correlation ranker had been scored on them, among 220 others, but was not fitted on them.

| | Incidents |
| --- | ---: |
| Pass every rule of the first set | 46 |
| Not in the first set | 36 |
| Undone on its own | 36 |
| The alert still says something | 34 |

| Incident | Reverted by | Commits in window | Hours to revert | Alert title |
| --- | --- | ---: | ---: | --- |
| RF-go-01 | `d24c65d8bf` | 98 | 8.3 | XXLOR is broken on 1.8, but XXLORQ is identical and still supported |
| RF-go-02 | `5e6475598c` | 56 | 1.9 | lazy resolution APIs at this moment. And it consistently failed after |
| RF-go-03 | `9255163091` | 40 | 3.8 | This appears to have broken a bunch of builders. |
| RF-go-04 | `0d6b317ee6` | 51 | 3.5 | Breaking some builders (387, mips, mips64) |
| RF-go-05 | `9d3d4461a5` | 18 | 51.8 | The test added in this commit fails on several |
| RF-go-06 | `e6ba19f913` | 27 | 4.7 | while the new error messages are more informative, |
| RF-go-07 | `f5aecc1d1d` | 14 | 50.4 | broke the multi-device Android builder. And the wait logic is moving to the exec wrapper a |
| RF-go-08 | `0e0f798624` | 39 | 1.6 | Breaking all Darwin and FreeBSD builds. Trybots did not pass for this. |
| RF-go-09 | `430b9cb92f` | 63 | 27.6 | It broke all the darwin builders; it's also not |
| RF-go-10 | `43cd907017` | 10 | 69.6 | Failing Darwin-arm builds because that testing environment does not access testdata |
| RF-go-11 | `d4d8237a5b` | 37 | 4.5 | Broke the ssacheck and -N-l builders, and the -N-l fix looks like it will take some time a |
| RF-go-12 | `a1b85ee754` | 50 | 21.3 | This broke ELF layout on arm, arm64, mips*, mips64*, ppc64*, and s390x. |
| RF-go-13 | `b0b0921220` | 68 | 27.8 | It breaks the dragonfly trybot, in which there are sometimes (non-deterministically) Event |
| RF-go-14 | `8bb8eaff62` | 34 | 4.2 | Seems to have broken the darwin/386 builder, the toolchain is barfing on the new inline as |
| RF-go-15 | `644d14ea0f` | 35 | 51.3 | It broke build of golang.org/x/exp/shiny/iconvg |
| RF-go-16 | `b55eedd173` | 61 | 3.0 | broke LR architectures (arm64, ppc64, s390x) |
| RF-go-17 | `1fadbc1a76` | 61 | 1.8 | breaks the build on some architectures, reading unmapped pages? |
| RF-go-18 | `8064f82a15` | 41 | 2.3 | I was wrong. It still fails on the builders. |
| RF-go-19 | `f612cd704a` | 42 | 3.6 | this change caused the runtime tests on all linux/amd64 and linux/386 builders to timeout |
| RF-go-20 | `3cf1ce40bd` | 43 | 1.6 | broke noopt build, compiler performance regression, new Curfn uses |
| RF-go-21 | `68da265c8e` | 38 | 1.7 | I have a guess why the S390x is failing. No clue on the 386 yet. |
| RF-go-22 | `d83af90a89` | 47 | 3.4 | Broke trybots. (misc-vetall builder is busted) |
| RF-go-23 | `b59a405656` | 21 | 2.8 | The presence-of-optimization test program is fragile, breaks under noopt, and might break  |
| RF-go-24 | `b83350a2e0` | 27 | 3.7 | submitted without TryBots and it broke all three race builders. |
| RF-go-25 | `d1bfa3c68d` | 51 | 7.1 | commit seems to be causing flaky failures on the builders. See |
| RF-go-26 | `f6b4c88941` | 67 | 25.7 | This CL was causing failures on a large regression test that we run |
| RF-go-27 | `2cc0f22096` | 37 | 21.1 | The commit had a wrong prefix in the description line, probably |
| RF-go-28 | `9cc9e95b28` | 88 | 4.8 | This broke solaris, which apparently does use the upper 17 bits of the address space. |
| RF-go-29 | `9f0055a232` | 87 | 3.4 | but I don't need the fix myself. |
| RF-go-30 | `b619d5573e` | 76 | 27.0 | The current go-get strategy doesn't support cases that servers |
| RF-go-31 | `08dbd8ae6d` | 77 | 19.3 | This seems to have broken arm64 in a mysterious way. Will try again later. |
| RF-go-32 | `7bebccb972` | 75 | 45.8 | This broke pprof. See the comments at 9491. |
| RF-go-33 | `f8bcebe47c` | 24 | 5.4 | The change has broken darwin and netbsd builders. It needs to be tested properly. |
| RF-go-34 | `2adc3bd6ef` | 74 | 1.6 | No actual bug in this CL AFAIK, but I'll fix the other bug later and then roll this forwar |
