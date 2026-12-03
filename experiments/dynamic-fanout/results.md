# Four-way fan-out, Nix 2.36.0

The frozen repository source was `/nix/store/cyr3rqnf1x4xs6lybp599c87mi3hvi5w-source`, based on `b02fdbcf9a2de55c4799523830d0364edd8006ba` with the fan-out expressions applied. The four Cargo plans had 15, 34, 59, and 168 package records respectively. Runs used a local x86_64 Linux builder on an AMD Ryzen 9 9950X3D, with eight jobs and two cores per job. The seed store was populated with immutable sources, vendor inputs, and toolchains, not plans, producers, fixture crate outputs, or final aggregates; no network substitution was enabled for the private cold timed runs.

All four emitted dynamic derivation files were byte-identical to their IFD counterparts. All four binaries were byte-identical and ran successfully (`sample-bin` output and `--version` for ripgrep 15.1.0, fd 10.4.0, and bat 0.26.1).

| Four-way test (seconds) | IFD | Dynamic |
|---|---|---|
| Warm no-op, three samples | 5.394, 4.316, 5.120 | 1.683, 2.563, 3.325 |
| Evaluate with no plans cached, two samples | 22.188, 74.203 | 7.516, 4.996 |
| Cold end to end, one completed pair | 135.694 | 211.669 |
| Cold time to first crate build | 9.976 | 59.286 |

The preflight built dynamic first and IFD second in the same store; those build times are not comparable and are not included.

The trace shows actual overlap: the four dynamic planners started between
10.14 and 10.63 s, and the four nested producers overlapped from 13.04
to 58.52 s. The first crate started at 59.29 s, before the last producer
finished at 63.19 s. IFD realized the four plans serially, finishing the
last at 8.32 s. Parallel graph production therefore worked, but on this
host it did not offset the cost of the nested evaluators. The two cold
evaluation samples are noisy; the one full cold pair is not a distribution.

**Cache-only tests:** Both final paths were present in a local binary cache along with their runtime closures and the four plan outputs. Fresh seeded stores with builders disabled did not realize either installable: the IFD control requested uncached crate outputs, while dynamic tried to realize a producer. This does not establish a relative cache advantage. A second export using installables (instead of known output paths) failed while adding a generated `.drv` whose referenced `.drv` was not valid in the destination cache.

## Shared-evaluator follow-up

Using the same four pinned workspaces, the shared route used one recursive
Nix evaluator and one nixpkgs import. Its emitted aggregate referenced the
same four per-app `.drv` files byte-for-byte as IFD and separate dynamic
producers. The twelve resulting executables matched across routes and ran.

The follow-up snapshot was `/nix/store/gczh953mkjikh9x2dd083h35c9j2xybz-source`
with nixpkgs at `b86751bc4085f48661017fa226dee99fab6c651b`.
Nix was 2.36.0 outside the sandbox and 2.34.6 inside. Trial stores had
identical valid-path inventories, no network substitution or remote
builders, and the same eight-job, two-core-per-job settings. Preflight
reused the host store and is excluded from timings.

| Cold metric (seconds, one matched set) | IFD | Separate dynamic | Shared dynamic |
|---|---:|---:|---:|
| Aggregate `drvPath` returned | 7.891 | 2.723 | 3.800 |
| First crate build starts | 6.580 | 44.725 | 44.087 |
| Runnable aggregate | 106.374 | 183.241 | 289.744 |

Evaluation includes planning for IFD but does not execute the recursive
evaluators: dynamic routes defer that work to realization. The shared
producer waits on all four plans and adds a final symlink derivation.
Sharing did not materially improve time to first crate, and its aggregate
finished last in this run. One matched set does not isolate the cause of
the end-to-end gap or establish its size across runs.

The cache-only positive control passed on Nix 2.36.0: a conventional
input-addressed aggregate and its four runtime leaves were retrieved from a
local file cache both by known output path and by installable. The probes
used separate fresh private stores with local and remote builders disabled.
This establishes that the cache transport and installable substitution work
for conventional outputs, not that a cache can resolve generated CA graphs.

All three actual aggregate closures also transferred successfully by known
output path. But with builders disabled and a cache containing the final
runtime closures and all four plan outputs, no fan-out installable realized
in fresh seeded stores. IFD requested build-time crate outputs outside the
exported runtime closure; each dynamic route requested its producer.
This tests a runtime-closure cache, not a cache or seed that also provides
generated derivations and their realization mappings.

Raw timing and cache evidence is under `/var/tmp/unit2nix-shared.qFVii3` on
the measurement host.

## Direct derivation control

The control built the four pre-instantiated app `.drv^out` installables
from the same snapshot. The comparison used the `shared` installable,
with IFD disabled on both routes. Each run used a fresh private store, no
substitution or remote builders, eight jobs, two cores per job, and CPU
affinity restricted to logical CPUs 8–15 and 24–31 on one CCD. The order
was direct, shared, shared, direct, all sequential on the same host.

Both seeds had the same non-derivation paths and no measured outputs.
Importing the direct `.drv` closure brought in 243 additional non-`.drv`
paths; those paths were also copied into the shared seeds. Only the
direct seed had the 1,854 extra `.drv` paths. Preparation was untimed:
this is a control for compilation and graph delivery, not an end-user
estimate for obtaining and importing the derivations.

| Trial order | First crate (s) | First to last crate (s) | Runnable outputs (s) |
|---|---:|---:|---:|
| Direct 1 | 0.720 | 95.946 | 96.790 |
| Shared 1 | 21.302 | 97.111 | 118.799 |
| Shared 2 | 30.597 | 97.951 | 128.873 |
| Direct 2 | 0.530 | 95.421 | 96.038 |

All four app `.drv` files and all 263 Rust `.drv` files matched the
reference bytes in every run. The four independently built app NAR hashes
matched across all runs; the wrappers contain the binaries, not symlinks to
them. Median same-crate wall time was 1.04× and 1.09× direct in the two
pairs, with mean build concurrency between 6.16 and 6.48. Process CPU and
host I/O counters are retained with the traces, not attributed per crate.

The large post-start gap in the unpinned run did not reproduce here. The
shared route lost 22–33 s end to end, almost all before the first crate;
the shared producer itself took 15.2–21.0 s. Profile recursive evaluation
and store registration separately before changing compilation or graph
semantics. These trials do not isolate which changed host or seed condition
accounts for the earlier gap.

Raw evidence: `/var/tmp/unit2nix-direct.6O5coG` on the measurement host.

## Producer cost split

Timed the inner Nix 2.34.6 command in the shared producer on the same
pinned snapshot and CPU set, with plans pre-realized and a fresh private
seed for each probe. Read-only `nix-instantiate --eval --strict --attr
drvPath` forced the aggregate path but did not register it. Both probes
predicted the ordinary generated `.drv` path. All six write-enabled
probes emitted the original text-addressed `.drv` bytes.

| Inner command | Wall time (s), two samples |
|---|---:|
| Read-only evaluation | 0.725, 1.423 |
| Normal instantiation | 9.391, 27.699 |
| Automatic store deduplication disabled | 29.759, 17.438 |
| Metadata fsync disabled | 25.957, 23.695 |

The write-enabled command spent only 1.1–2.4 CPU seconds in the measured
child process, which excludes the recursive server. This points at work
on the recursive store path, not at slow Nix expression evaluation; the
probe does not split daemon protocol, scheduling, and disk costs. Neither
store setting demonstrated a repeatable win; no default was changed.
Raw profiler evidence: `/var/tmp/unit2nix-profile.VvIp4V`.

### Reuse the producer build trace

Copying the producer by `.drv^out` between private local stores transferred
its build trace (the output-to-path mapping) and generated `.drv` closure.
The unsigned trace needed an explicit trust override for this scratch-only
copy; no global trust setting was changed. The copied trace alone was not
enough: the producer still required the four plan paths to resolve. After
seeding those paths, the original `sharedProducer` installable returned
the exact output with all builders disabled.

Starting from that seed, with no compiled crate or app outputs present,
the unchanged `shared` installable started its first crate in 2.255 s
without running the producer. All 267 app and crate `.drv` files matched
the reference bytes, and all four rebuilt app NAR hashes matched. This
demonstrates reuse once imported, not a net speedup including transfer:
the build took 147.299 s and the import was outside the timed interval.
This is local-store reuse, not proof of substitution through a signed
binary cache. Raw evidence: `/var/tmp/unit2nix-reuse.KPCx3l`.

### Signature-checked binary cache

With Nix 2.36.0, a `file://` cache successfully substituted the shared
producer by installable in a fresh private seed with all builders disabled.
The cache held the four plan outputs, generated `.drv` closure, and
producer build trace; it held no compiled crates or application outputs.
The test used an ephemeral key and per-command signature enforcement and
trust settings. The cache URL's `secret-key` signed NAR metadata but did
not sign the existing producer trace. With that cache the plans substituted
and Nix rejected the unsigned trace. Without the trusted public key even
the plans were rejected. Building the original producer in a scratch store
with `secret-key-files` set to the ephemeral key signed the trace; copying
that output by `.drv^out` exported the signed trace along with its closure.

| Fresh-store probe | Elapsed (s) |
|---|---:|
| Producer substituted by installable, builders disabled | 17.187 |
| Signed-cache shared build: time to first local crate | 16.092 |
| Signed-cache shared build: runnable outputs | 150.895 |

The full build did not run the producer; it built all 263 crates locally.
All 267 app and crate derivations matched the reference bytes, and all
four independently built app NAR hashes matched. Timings include graph
transfer and registration, but not publishing the cache. One local-file
sample shows that signed substitution preserves exactness, not a net
end-to-end win over regenerating the graph or a result for network caches.
Raw evidence: `/var/tmp/unit2nix-signed.nyaZsH`.

### HTTP graph delivery

Used the same signed cache and frozen source, served over loopback HTTP/1.1
with either no added delay or 20 ms of server-side delay per response.
This isolates sensitivity to request latency; it does not model TLS,
bandwidth limits, packet loss, or a production cache server. All trials
started in fresh private stores with the same valid-path inventory and
used the same CPU affinity as the direct-derivation trials. Each HTTP
trial used a fresh endpoint to avoid warming Nix's narinfo cache.
Regeneration had no substituters; cache-only producer probes disabled all
builders and enforced signatures.

| Time to realize the producer installable | Elapsed (s) |
|---|---:|
| Regenerate, no cache | 15.091, 16.548 |
| HTTP, 0 ms delay, 25 connections / 16 substitution jobs | 8.332 |
| HTTP, 20 ms delay, 25 connections / 16 substitution jobs | 4.664, 4.310 |
| HTTP, 20 ms delay, 64 connections / 64 substitution jobs | 33.971, 21.909 |

Every path produced byte-identical aggregate `.drv` bytes. Each HTTP
producer probe fetched 274 `.narinfo` files and 274 NARs, plus the signed
trace. Default-concurrency HTTP delivery beat regeneration in these runs.
The single zero-delay sample was slower than the delayed pair, so these
samples don't estimate the effect of latency alone. Raising both limits
was slower in this setup; the experiment does not isolate which limit or
server behavior caused that. No defaults changed.

The separate full build at 20 ms with default concurrency skipped the
producer, started its first crate at 4.609 s, and finished in 114.349 s.
It built all 263 crates locally; all 267 app and crate `.drv` files and
four app NAR hashes matched. This is one full build, not a paired
end-to-end speedup estimate. Raw evidence: `/var/tmp/unit2nix-http.2c2xXy`.

### Paired remote-cache full builds

Served the same signed graph-only cache from a separate host (`aspen3`)
over HTTP/1.1 through an authenticated SSH tunnel. No delay was injected.
Remote builders were disabled: all crate compilation ran on the same
client. The control regenerated the shared graph locally with no cache.
Both routes used the same frozen source, fresh private stores cloned from
one checked seed, the same CPU affinity, and eight jobs with two cores per
job. The four runs were ordered regeneration, remote, remote, regeneration.
The timer includes serving and registering cache objects, but excludes
uploading the cache and creating the SSH tunnel.

| Run order | First crate (s) | Crate build span (s) | Runnable outputs (s) |
|---|---:|---:|---:|
| Regenerate 1 | 12.968 | 120.934 | 134.171 |
| Remote cache 1 | 3.426 | 116.217 | 120.318 |
| Remote cache 2 | 3.293 | 170.008 | 173.779 |
| Regenerate 2 | 56.397 | 126.479 | 183.212 |

Both cache runs skipped the producer. All four runs rebuilt 263 crates;
all 267 app and crate `.drv` files and all four app NAR hashes matched the
reference. The cache removed 9.5 s and 53.1 s from time to first crate in
the two pairs. The total wins were 13.9 s and 9.4 s, but the crate build
span varied by 54 s between cache runs. These runs support a startup win
on this endpoint, not a reliable end-to-end speedup estimate. No defaults
changed. Raw evidence: `/var/tmp/unit2nix-remote.ggtrB7`.

### Final installable with all builders disabled

Used the original `shared` installable, the same frozen graph, three
independent copies of the same seed, and signature enforcement with
ephemeral keys. All probes disabled local and remote builders and IFD.
The publisher built in a separate store, signing the realized build
traces. Probe times exclude publisher builds and cache export.

| Signed file-cache contents | Fresh-store result |
|---|---|
| Plans and final runtime closure | Failed in 6.742 s: could not obtain producer output |
| Above plus generated derivation closure and seven build traces | Failed in 8.153 s: requested uncached crate outputs |
| Above plus 527 realized crate output paths and their closures | Passed in 3.509 s, no builds |

The last run returned the exact reference aggregate path; all four app
NAR hashes matched the independently built reference. Nix reported 284
paths fetched and 12.75 MB of compressed transfer. The broad export grew
the cache's on-disk size from 45 to 681 MiB, so publication cost and cache
size should not be confused with bytes fetched by the client. This test
shows a sufficient cache, not that all 527 crate outputs are required or
that the timing generalizes to a remote endpoint. Raw evidence:
`/var/tmp/unit2nix-fullcache.cadTu7`.

### Reduced signed publication

Traced the expanded signed cache with HTTP/1.1 on loopback. The broad
control successfully looked up 284 distinct `.narinfo` entries, just
four of which were crate output paths. All four were downloaded. The
reduced publication used the fetched paths and all seven signed trace
targets as roots, retained every transitive NAR reference, and reused the
metadata, payloads, and traces byte-for-byte. The original cache was not
modified. Each probe used a fresh copy of the original seed and a fresh
HTTP endpoint, with signature checking on and all builders and IFD off.

The broad publication contained 697,119,092 bytes; the first passing
reduced publication contained 32,708,539 bytes (95.3% smaller). Both
served the same 7,098,996 bytes of compressed NAR payloads. These sizes
count file contents, not allocated filesystem blocks.

| Publication | Crate outputs in cache | Cache-only result |
|---|---:|---|
| Broad control | 527 | Passed in 7.753 s |
| Reduced, two independent stores | 4 | Passed in 10.028 and 6.480 s |
| Omit any one of the four | 3 | Failed in all four probes |
| Omit all four | 0 | Failed |

Each passing run returned the original aggregate path without building
anything, matched all 267 app and crate derivation bytes, and matched all
four app NAR hashes. The four retained crate paths were the `out` outputs
of sample-bin, ripgrep, fd-find, and bat. Their individual omissions show
that none can be dropped from this candidate with this seed. This does not
establish a globally minimum closure or a reliable startup-time win. Raw
evidence: `/var/tmp/unit2nix-reduced.akvjt1hn`.

### Transport compression

Re-encoded the same reduced cache from xz to zstd at levels 3 and 15.
For every payload, verified the original uncompressed NAR size and hash,
then verified that decompression after transcoding returned exactly the
same bytes. Only `.narinfo` encoding fields (`URL`, `Compression`,
`FileHash`, `FileSize`) changed; all path signatures and signed build
traces were retained. Cache-only trials used fresh matched stores, fresh
loopback HTTP endpoints, signature enforcement, and no builders or IFD.
Codec order was xz, zstd 3, zstd 15, zstd 15, zstd 3, xz.

| Encoding | Publication bytes | Unique compressed NAR bytes fetched | Cache-only seconds |
|---|---:|---:|---:|
| Original xz | 32,708,539 | 7,098,996 | 13.451, 16.094 |
| zstd 3 | 41,548,910 | 8,714,372 | 7.800, 40.393 |
| zstd 15 | 38,121,982 | 8,109,157 | 12.365, 13.076 |

Every trial fetched the same 280 distinct NAR objects, returned the same
aggregate path, and matched all 267 app and crate `.drv` files and all
four app NAR hashes. Neither alternative demonstrated a reliable latency
win with two samples. Keep xz where publication and transfer size matter:
zstd increased transferred bytes by 14–23%. Raw evidence:
`/var/tmp/unit2nix-codecs.odg6m1cw`.

The four top-level binary NARs account for about 80% of unique xz payload
bytes, and the app copies already share their payload URLs. A separate
startup optimization is to prefetch the signed generated graph into a
reusable worker seed, then fetch app outputs on demand. Measure the
one-time seed cost and subsequent per-worker requests separately; don't
change the app wrappers if exact NAR identity is required.

### Reusable signed graph seed

Prefetched `sharedProducer` by installable from the reduced signed xz
cache into one fresh copy of the original seed. IFD and all builders
were disabled. The prefetch added 3,514 registered paths (including
derivations instantiated by evaluation), but no compiled crate or app
outputs. Two jobs cloned that prepared store; two control jobs cloned
the original seed. All ran the unchanged `shared` installable against
fresh loopback cache endpoints with signature enforcement, in the order
control, prefetched, prefetched, control. Timings exclude store cloning.

| Step | Elapsed (s) | HTTP requests | Unique NAR payloads | Compressed NAR bytes |
|---|---:|---:|---:|---:|
| One-time graph prefetch | 4.334 | 551 | 274 | 1,443,124 |
| Unprefetched job | 2.670, 6.944 | 582 | 280 | 7,098,996 |
| Prefetched job | 1.166, 1.016 | 32 | 6 | 5,655,872 |

Every job returned the reference aggregate path and matched all 267 app
and crate derivations and four app NAR hashes. The prefetched jobs made
94.5% fewer requests. The one-time prefetch moved work ahead of the job,
not out of the single-job critical path if done on demand. For the two
sampled jobs, total measured time including one prefetch was 6.516 s
versus 9.614 s for two unprefetched jobs. This excludes distributing the
seed and does not establish a general break-even point. Raw evidence:
`/var/tmp/unit2nix-worker.in_xdi89`.

### Head-to-head `sample-bin` pilot

Same sample source, byte-identical Cargo.lock, native x86_64 Linux,
release/default-feature builds, nixpkgs `b86751bc4085f48661017fa226dee99fab6c651b`,
and Rust 1.94.0 for compilation. crate2nix 0.15.0 regenerated its Nix
plan: the repository's older fixture used quote 1.0.44 rather than
1.0.45. cargo2nix 0.12.0 was pinned at
`a709c74619e1a2b68ed12bb398e12fbe29d69657`, generated with `--locked`, and
used the common nixpkgs cargo and rustc via an explicit toolchain.
The static unit2nix route used the checked-in plan; the dynamic route
used `shared` with one workspace. Preparation of checked-in/generated
plans and caches was outside the build timings; dynamic cold includes
its in-build plan generation. Cargo2nix's unlocked default would
update the fixture lockfile and was excluded.

| Route | Cold runnable (s) | Signed file-cache only (s) | Published bytes |
|---|---:|---:|---:|
| unit2nix, checked-in plan | 30.044 | 1.543 | 10,315,483 |
| crate2nix | 62.541 | 1.591 | 10,315,399 |
| cargo2nix | 20.349 | 2.374 | 10,315,251 |
| unit2nix, shared dynamic | 31.177 | 1.986 | 19,078,165 |

The four cold trials and four cache-only trials each used fresh copies of
one common non-crate seed. Each cold trial built 15 crates. Cache-only
trials enforced signatures with local and remote builders disabled;
each matched its own cold output path, binary bytes, and runtime-closure
NAR hashes. The dynamic cache includes plans, signed traces, and the
top-level crate output; the three static caches publish runtime closures.
All four binaries printed identical smoke-test output. The two unit2nix
routes produced identical binary bytes; the other tools did not.

An additional dynamic run prefetched the signed producer in 4.967 s,
then realized the exact final output in 2.544 s with builders disabled.
One sample per route (with different build implementations and no order
rotation) is a functional pilot, not a ranking. It does not measure
isolated generation, time to first crate, or ripgrep. Raw evidence:
`/var/tmp/unit2nix-compare.uvD4WM`.

### Head-to-head ripgrep 15.1.0

Used the original pinned ripgrep source (`4519153e5e461527f4bca45b042fff45c4ec6fb9`),
the same lockfile, compiler, nixpkgs, and comparator versions as the sample
pilot (with ripgrep's own lockfile). All routes built the default-feature
release `rg` binary, without optional PCRE2. Cold runs used eight jobs, two
cores per job, the same pinned CPU set, independent copies of one seed, no
substitution, and no remote builders. The static unit2nix route used a
pre-generated plan; the dynamic route requested only the ripgrep producer,
not the multi-app shared aggregate. Cold order was unit2nix, crate2nix,
cargo2nix, dynamic, then the reverse. Each signed-cache probe cloned the
same seed and disabled local builders, remote builders, and IFD.

| Route | First crate (s), two runs | Cold runnable (s), two runs | Signed file-cache only (s) | Compressed transfer (MB) |
|---|---:|---:|---:|---:|
| unit2nix, pre-generated plan | 1.86, 11.00 | 50.54, 67.21 | 2.64 | 1.394 |
| crate2nix | 2.25, 1.59 | 82.07, 54.47 | 4.07 | 1.394 |
| cargo2nix | 5.06, 3.70 | 39.91, 48.31 | 4.08 | 1.522 |
| unit2nix, dynamic producer | 23.73, 28.72 | 85.32, 89.32 | 5.79 | 2.972 |

One-off preflight generation took 1.392 s for crate2nix and 0.405 s
for locked cargo2nix. In the two dynamic runs, the planner build took
1.092 and 0.483 s and the recursive producer took 19.324 and 24.806 s.
The generator CLI timings and planner build events have different timing
boundaries and are not an isolated generator speed comparison.

Every cold run built 34 crates. All runs agreed on reported version,
PCRE2/SIMD settings, and smoke-test search output. Each route's two cold
runs and cache-only run matched its own output path, binary SHA-256, and
runtime-closure NAR hashes. The two unit2nix binaries also matched each
other byte-for-byte; the comparator binaries differed. Cargo2nix
finished fastest in both cold runs; the dynamic route was slowest in both
cold runs and the single cache-only pass. This single-workspace result
does not test the multi-workspace prefetch optimization. Raw evidence:
`/var/tmp/unit2nix-rg.PHhSme`.

### Two-workspace signed-cache prefetch comparison

Compared one aggregate containing `sample-bin` and ripgrep, with the
same sources, lockfiles, toolchains and comparator plans as the previous
two pilots. The generated-plan routes used a conventional input-addressed
aggregate; dynamic used the existing `shared` route with `count = 2`.
The static caches held the aggregate runtime closure; the dynamic cache
also held the graph, signed traces, plans, and two top-level crate outputs.
For worker preparation the static routes instantiated their aggregate
`.drvPath` without building, and dynamic fetched the signed producer by
installable. No prepared store contained compiled crates or app outputs.
Each job cloned the same base or the route's prepared seed; each used a
fresh loopback HTTP endpoint, enforced signatures, and disabled IFD and
all builders. Timings exclude store cloning, cache publication and seed
distribution. Route order and prepared/unprepared order were reversed in
the second round.

| Route | One-time preparation (s) | Unprepared jobs (s) | Prepared jobs (s) | Requests per job, unprepared → prepared |
|---|---:|---:|---:|---:|
| unit2nix, pre-generated plans | 1.767 | 13.100, 1.617 | 1.818, 1.919 | 3 → 3 |
| crate2nix | 2.878 | 5.375, 1.417 | 3.887, 0.966 | 3 → 3 |
| cargo2nix | 4.083 | 6.945, 3.975 | 1.567, 1.567 | 3 → 3 |
| unit2nix, shared dynamic | 5.272 | 2.673, 2.821 | 2.509, 1.266 | 128 → 20 |

Dynamic prefetch served 260,440 compressed bytes and 53 unique NARs in
109 HTTP requests. Per-job dynamic compressed payload fell from 1,837,628
to 1,577,188 bytes (57 to 4 unique NARs); static routes were unchanged at
one NAR and 1.43–1.56 MB. The static aggregate copies both binaries into
one output, while the unchanged dynamic aggregate links to separate
application outputs. This compares their delivery shapes; it does not
isolate file layout from graph format. Each of 16 jobs matched its own
reference aggregate path, runtime-closure NAR hashes, and both binary
SHA-256s with zero builds. Both unit2nix routes also matched each other
at the executable-byte level.

Prefetch removed 84% of dynamic per-job requests but did not beat the
static routes on request count. Including one-time preparation, the two
dynamic jobs took 9.047 s versus 5.494 s without preparation. The timing
variation, with two observations per condition, does not support a
cross-tool latency ranking. Raw evidence: `/var/tmp/unit2nix-batch.CRfNTs`.

### Two-workspace cold compilation after graph prefetch

Reused the exact two-app installables and seed from the cache experiment.
The prefetch arm fetched only `sharedProducer` by installable with
signature verification and builders disabled, then cloned that seed for
each cold build. Verified that neither seed contained any compiled crate
or aggregate outputs. Timed compilation disabled substitution, remote
builders, and IFD for every arm and used the same pinned CPUs, eight
jobs, and two cores per job. The second round reversed the first round's
order. Seed cloning and output verification were outside the timer.

| Route | First crate (s), two runs | Runnable batch (s), two runs | Crate builds per run |
|---|---:|---:|---:|
| unit2nix, pre-generated plans | 1.28, 2.05 | 44.51, 64.08 | 48 |
| crate2nix | 1.91, 3.33 | 46.17, 76.56 | 48 |
| cargo2nix | 2.41, 7.09 | 30.89, 56.56 | 49 |
| unit2nix, dynamic regeneration | 10.63, 24.40 | 64.56, 79.13 | 48 |
| unit2nix, signed graph prefetched | 1.63, 1.17 | 47.39, 48.61 | 48 |

The one-time signed graph prefetch took 1.81 s and substituted 53 paths.
The prefetched builds ran no producer and substituted no paths during
compilation. Compared with dynamic regeneration, prefetch saved 17.17 s
and 30.52 s end to end before charging seed preparation. It brought the
first crate start into the range of the pre-generated unit2nix route.
The large differences between rounds do not support a fixed cold-build
ranking across the tools: cargo2nix finished first in round one, while
prefetched unit2nix finished first in round two.

All ten builds matched their published aggregate paths, runtime-closure
NAR hashes, and both executable SHA-256s. The two dynamic conditions
built the same 48 crate derivations, which matched byte-for-byte. Raw
evidence: `/var/tmp/unit2nix-batchbuild.Wk8NR3`.

### Two-workspace no-op and one-line rebuilds

Cloned each completed batch build into a private store. No-op runs used
the original installables and input paths. Edited runs changed the sample
library's greeting from `Hello` to `Howdy`; both Cargo manifests and both
lockfiles stayed fixed. The static routes reused their plans. The edited
dynamic adapter replaced only the sample source and plan in the shared
producer, using the original ripgrep replay and plan. Source freezing,
store cloning and output checks were outside the timer. IFD, remote
builders, and substitution were disabled in every timed run.

| Route | No-op median (s), three runs | Edited rebuild (s), two runs | Crates rebuilt |
|---|---:|---:|---|
| unit2nix, pre-generated plans | 1.233 | 5.040, 5.547 | sample-lib, sample-bin |
| crate2nix | 1.139 | 6.626, 6.200 | sample-lib, sample-bin |
| cargo2nix | 2.092 | 10.630, 7.370 | sample-lib, sample-bin, sample-macro, sample-build-script |
| unit2nix, shared dynamic | 1.569 | 19.564, 25.970 | sample-lib, sample-bin |

All twelve no-ops started zero builds and matched their original output
paths and runtime-closure NAR hashes. Both dynamic edit runs rebuilt one
sample planner and the shared producer, then the same two crate `.drv`
paths as static unit2nix. The first crate did not start until 18.18 and
22.35 s. No route rebuilt ripgrep, and its executable hash was unchanged
within each route. Both edit runs per route printed the new greeting and
matched each other on output path, both binary hashes, and runtime-closure
NAR hashes. Edited static and dynamic unit2nix binaries matched each other
byte-for-byte. Raw evidence: `/var/tmp/unit2nix-rebuild.pC0zkU`.
