# Build 12340 strict CPU AOT raid trial

The authorized target was the existing Northshire formation on the loopback Wrath Trial realm. The test used its own ruRU client, WTF, Interface, Cache, Logs, copied user preferences and offscreen drawable. The mounted game archives supplied the assets. The realm checks used read-only SQL.

## Measured raid

The cold strict launch rendered Macsmoke at the saved Northshire camera with the boss, formation of casters and overlapping spell effects. The separate JIT control ran second, after the strict process exited and the server naturally cleared its session. Both processes used the same AArchX executable, WineMetalGL dylib, offscreen 5120 × 2880 viewport, default framebuffer with four samples, highest supported graphics profile, VSync off and uncapped frame limits. All in-client graphics values matched between arms. The server recorded map 0, zone 12 and the saved pose (−8947.2197, −133.353, 83.6899), orientation 6.11982. The before/after snapshots matched all 25 spawn positions, 25 cast schedules and the boss animation row.

| Mode | Unique GPU completions | Intervals | FPS | Game-thread CPU median / p99 | Swap wall median / p99 | GPU completion gap median / p99 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Strict AOT | 134 | 133 | 2.229 | 369.133 / 809.018 ms | 399.078 / 833.329 ms | 392.898 / 838.666 ms |
| JIT | 4,107 | 4,106 | 68.436 | 14.525 / 16.797 ms | 14.564 / 16.857 ms | 14.559 / 17.478 ms |

Each arm had one visually verified, warmed 60-second acquisition window. WineMetalGL sampled `CLOCK_THREAD_CPUTIME_ID` at swap entry on the calling game thread. Adjacent samples on the same thread give consumed CPU time, including synchronous renderer CPU work. Sleep, blocked time, other threads and GPU execution are excluded. The analyzer matched every interval to consecutive draw-bearing GPU completions, required increasing timestamps, and used nearest-rank p99. FPS is the number of completion intervals divided by the time between first and last GPU completions (59.666 s for AOT, 59.997 s for JIT). Each arm had one process, one surface and one swap thread in the selected interval. The AOT median CPU cost was 25.4 times the JIT median for this pair. [Exact clocks, counters, settings and fixture checks](raid-measurement.json).

The strict window covered GPU sequences 935–1068 with 859–1,126 draws per frame. Its after-window readback recorded 35,236,874,211 client instructions, 26,948,974 guest-library instructions, 97,340,166 host ABI traps, 98,381,792 import-stub steps and eight CPUID calls. The cold process recorded `runtime_translations=0 forbidden_tier_entries=0 jit_created=0`. The comparator executed `ocerz_jit_exec_run_at` and `jit_exec_one` in a separate pre-timing sample. Its verified window used sequences 4762–8868.

The client combat logs appended 2,565 and 2,280 complete heal records during the AOT and JIT acquisitions. In each log five fixture healers affected all 25 actors. The full schedule was verified independently by SQL. The first automatic AOT readback after the UI reload still showed the loading screen. The reported AOT interval began after a later, visually confirmed raid frame and a fresh 12-second warmup. The final AOT artifact covered 2,911,344 client instruction sites, 11,012,360 of 12,057,024 client code-section bytes (91.34%), with 148 static frontier addresses. The world measurement establishes coverage for this observed path. After both clients exited, a second offline build reproduced the final artifact byte for byte (SHA-256 `aad6522e9efd78151753533657ce7d4a57c59668aa119735beaae0ceac32af4a`). At 15:51:25 UTC, a final read-only check found the character and account offline, all 25 matching positions and all 26 schedule rows.

The private evidence in this worktree is under `build/astra-raid/private/a6` and `build/astra-raid/private/j1`. Each directory contains `raid.ppm`, `raid-after.png`, `raid-scenario.log`, `raid-combat.log`, the before/after SQL counts, `graphics.json`, `cpu.ns`, `gpu.ns` and `raid-window.json`. These commands reproduce the two rows from those raw clocks.

```sh
python3 aot/raid_frame_times.py build/astra-raid/private/a6 64131 525679372296083 525739379731916
python3 aot/raid_frame_times.py build/astra-raid/private/j1 88420 525910330854708 525970338049750
```

## Reproduction on the local installation

Use the pinned AArchX archive and the existing WineMetalGL driver headers. The build combines the strict m32 runtime and SSE bridge with the raid runbook's offscreen renderer and app-local input harness. The operator requests each stage after checking the preceding game readback. The renderer dylib used here had SHA-256 `89b4a032b95b9de1c2205aad24bffb783d349a6c7a4efcb1642c7c3a214f62cb`.

```sh
python3 aot/build_raid_runtime.py "$BASE_ARCHIVE" "$WMGL_INCLUDE" "$NEW_RUNTIME"
python3 aot/build.py "$I386_CLIENT" "$ARTIFACT" \
  --library "$GUEST_LIB/libgcc_s.1.1.dylib" --library "$GUEST_LIB/libstdc++.6.dylib"
python3 benchmarks/configure-raid-native-5k.py "$PRIVATE_GAME/WTF/Config.wtf"
cp -R benchmarks/fixtures/native5k/WrathNative5KWitness "$PRIVATE_GAME/Interface/AddOns/"
docker exec -i wrath-trial-db sh -c \
  'export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"; exec mysql --batch -uroot' < aot/raid-preflight.sql
netstat -an -p tcp | rg '127\.0\.0\.1\.(3724|8085)\s' | rg ESTABLISHED
aot/raid_launch.sh "$NEW_RUNTIME/ocerz" "$ARTIFACT" "$API_RUNTIME" "$WMGL_DYLIB" \
  "$PRIVATE_GAME" "$PRIVATE_HOME" "$NEW_RUN_DIR" < "$PRIVATE_FIXTURE_INPUT"
```

The run directory holds private readbacks and logs. The harness reads the fixture login from the private regular file attached to stdin. To reproduce combat logging, call `LoggingCombat(true)` in the private witness add-on's `PLAYER_ENTERING_WORLD` handler. Use the preconfigured fixture character and its saved camera. The profile and the presence of configured actors are prerequisites. A world frame, live settings and an in-world measurement window are separate observations.

1. Create `capture.req` in the run directory to take a private Metal backbuffer readback at the next drawable swap. On strict AOT, the matching entry in `client.log` includes the guest execution counters.
2. Verify the account form, repeat the read-only allocation and occupancy checks, then create `login.req`. After local authentication, request a fresh readback and verify Macsmoke on the character selection screen. Create `character.req` to preserve that screen and `enter.req` to enter.
3. Once the world is loaded, create `save.req` to issue the runbook's local UI reload for the graphics witness. Request `world.req` after the scene returns. Inspect the viewport, sample count, saved settings, world readback and live fixture log. Keep readbacks outside Git.
4. After the 12-second warmup following a visually confirmed raid frame, take the bounds of a 60-second window with `time.clock_gettime_ns(time.CLOCK_UPTIME_RAW)`. Allow the renderer to finish and flush samples beyond the window before running `python3 aot/raid_frame_times.py "$NEW_RUN_DIR" "$PID" "$START_NS" "$END_NS"`. The clocks are joined by process, surface and consecutive frame sequence. The swap clock measures CPU consumed on the calling game thread, including synchronous renderer work. The completion clock measures elapsed time between actual GPU-completed renders.

## World-loading coverage

The original artifact stopped during loading after the account was authenticated, Macsmoke appeared in the character readback and Enter was delivered. The first missing site was WoW `0x5cc307`, following `0x5cc305`. The instruction `movsx ax, byte ptr [ebx]` sign-extends the input byte while preserving the upper 16 bits of EAX and the flags. The cold process reported 32,999,222,327 client instructions, 28,041,442 guest library instructions, 91,989,470 host ABI traps, 625 returned initializers and eight guest threads. Runtime translations, forbidden tier entries and JIT creations were all zero.

The offline lowering change in `c35ec47` adds byte extension to a 16-bit destination and uses the existing partial-register write. In the differential test a memory byte of `0x80` changed EAX from `0x12345678` to `0x1234ff80`, preserving flags `0x213`. All 91 instruction snapshots matched the reference interpreter. The strict test ran with zero translations and zero JIT creations. Two offline builds produced identical bytes (SHA-256 `c5ab7738e1b61280452b2c0580e849ee4713afe7648ffb2d969c78147516e61c`). The client image contained 2,908,722 covered instructions, 11,000,686 of 12,057,024 code-section bytes and 159 static frontier addresses. The two guest libraries and 1,089 client import stubs are counted separately.

The retry reached `0x91bbcf` from `0x91bbcb` during world loading. The client read a 16-bit source for `cmovge ax, [ebp-0x1a]`. It stopped with 21,999,473,491 client steps, 24,390,207 library steps, 74,605,361 ABI traps and both strict counters zero. Commit `1051770` extends conditional moves to a 16-bit destination, including the unconditional source load of a memory operand. The comparison with the reference interpreter now matched all 94 steps, including taken and untaken conditional moves.

On the next run the realm reported the character online at 15:27:03 UTC. The virtual call at `0x4397a3` selected a `this`-adjusting thunk at `0x1af2e0`. Its vtable slot is at `0xe23540`. Both the RTTI descriptor and its type name use Mach-O `__const_coal` sections, in `__DATA` and `__TEXT` respectively. Commit `0f18ae7` recognizes that layout offline. The real-image regression recovers all three methods and rejects this thunk as a vtable root when the type name is empty. At the miss, the runtime reported 21,928,326,796 client instructions, 24,399,294 library instructions, 74,605,171 ABI traps and both strict counters zero. Server-side presence preceded the first verified world frame.

After the vtable fix, the realm again reported Macsmoke online. At client PC `0x702308` (previous `0x702305`) the next stop identified a 16-bit signed multiply with a word immediate. The runtime reported 22,684,356,456 client instructions, 24,534,623 library instructions, 75,165,845 host ABI traps and both strict counters zero. The offline compiler now implements word-width register, sign-extended immediate-byte and immediate-word IMUL forms. All 97 instruction snapshots matched the reference interpreter.

The following load reached a packed-float shuffle at `0x977b8e` from `0x977b8b`. The client broadcast lane zero of XMM2 to all four lanes. The same routine contains a second broadcast at `0x977bd4`. The new lowering specializes the immediate mask and preserves the input lanes until all four output lanes are selected. A memory permutation and an in-place register broadcast raised the differential sequence to 100 matching steps. The strict stop before that change recorded 22,457,225,232 client instructions, 24,585,407 library instructions and 74,971,537 ABI traps with both strict counters zero.
