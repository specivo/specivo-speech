# The media sandbox

Every upload is decoded by ffmpeg and ffprobe, large programs written in C that parse dozens of
container formats and codecs. A crafted file that exploits a bug in a demuxer or decoder would
run code as the worker's user. The service assumes this can happen and contains it in layers.

```mermaid
flowchart TB
  U["Uploaded file"] --> P["media/runner.py: the only code that starts a process"]
  P --> W["Whitelists: protocol file or pipe,<br/>plain containers, audio decoders only"]
  W --> L["Per run (Linux): rlimits, Landlock rules<br/>for exactly the files of this call,<br/>no TCP, no signals out"]
  L --> S["Per run (Linux, 0.3.0): seccomp filter:<br/>no sockets, no new processes"]
  S --> T["ffprobe / ffmpeg"]
  T --> K["After the run: the process group and<br/>anything it left behind are killed"]
  K --> O["Output copied out and checked again"]
  O --> C["Container: non-root, read-only root,<br/>no capabilities, pids and memory limits,<br/>network with the database only"]
```

## One call path

ffmpeg and ffprobe run only through `media.runner.run_media_tool`. No other module starts a
process, and a test checks the source for it. Every run uses:

- argument templates with slots, never a shell, with exactly one input (`-i`). The only runs
  without an input are the queries `ffmpeg -version`, `ffmpeg -encoders` (since 0.3.0) and
  `ffmpeg -muxers`, which read no file: a media worker runs the last two once at start, in a
  directory of its own under `SCRATCH_DIR`, to record which conversion presets and formats its ffmpeg can
  write, and `doctor` reads the version. They go through the same runner, launcher and sandbox;
- whitelists of protocols (`file` for jobs, `pipe` for the realtime worker; no network
  protocols, no playlists or concat scripts), of containers and of codecs;
- paths only inside the job's own scratch directory (made with mode 0700, removed on every way
  out);
- limits on wall time, CPU time, memory, output size and stderr size, and a scrubbed
  environment;
- the process group killed on every way out.

**What the tool can reach.** A file's first probe reads headers only, with no decoder list: no
frame is decoded, but each stream's decoder (video included) opens and parses its codec
header. That is the video surface left. Only audio-only files get a full probe. Every run that
decodes allows audio decoders only.

## Per run on Linux: Landlock

On Linux each tool run is started by a small launcher that, before running the tool:

- sets the parent-death signal and checks its parent is still alive;
- sets resource limits (address space, CPU, file size, 8 MB for the stack of a thread, no core dumps);
- applies **Landlock** rules for exactly this call:
    - the tool may execute and read the system directories;
    - a probe may read its input file;
    - a conversion may read its input and write one output file that the worker created
      beforehand; an M4A output may also be read back by the tool
      (the muxer moves its index to the front of the file it wrote: added in 0.2.0), and
      nothing else;
    - an edit's decode (added in 0.2.0) may read its input and write one raw PCM file; its
      encode may read that PCM file and write one output (an M4A output may also be read
      back, as for `playback-aac` conversions); its check may read the output's checked copy
      and write one PCM file;
    - a pipe run (realtime decoding) may touch no file;
    - nothing may be created, renamed, removed or listed anywhere;
    - with Landlock ABI 4 or later: no TCP bind or connect;
    - with ABI 6 or later: no signals to processes outside the sandbox, no abstract Unix
      sockets.

If any of this cannot be set up, the launcher exits with code 125 and a line carrying a random
per-run token (a tool cannot fake it), and the tool does not run.

`MEDIA_SANDBOX` sets what is required:

| Value | Behaviour |
|---|---|
| `required` | Default on Linux. A process that runs media tools (the daemon, the realtime worker) refuses to start below Landlock ABI 4 (Linux 6.7), and warns below ABI 6 (Linux 6.12) that a tool could signal it |
| `best_effort` | Use what the kernel offers; a warning at start names each missing protection |
| `off` | Limits only. Default on other systems (macOS has no Landlock). For development, and for [the local profile](../operators/local-profile.md#transcribe-only-files-you-trust) on macOS |

Without the sandbox a file that exploits a decoder has every right of the account that runs the
service. A server for other people's files needs `required`. The local profile on macOS logs a
warning at every start: it is for files from sources you trust.

Landlock must be enabled in the kernel's LSM list and allowed by the container runtime's seccomp
profile (Docker's default profile allows it).

## After each run

The daemon and the realtime worker are child subreapers: anything a tool started and left
behind becomes their child. After every run, also after a clean exit, the tool's process group
is killed while its leader is still a zombie, then every remaining child that is not a running
tool is killed and reaped, round after round until none is left (logged as a warning).

Only then is the output copied (no symbolic links, regular files only, with a size cap) into a
new directory that no call was granted, probed and checked again, and uploaded. A process left
behind cannot change the output after it was checked.

A conversion job's outputs (added in 0.2.0) are also decoded once from start to end before
they count: one more ffmpeg run through the same runner, with only the demuxer of the output's
container and the decoder of its codec (since 0.3.0; before, every whitelisted audio decoder and
container), read access to that one copy, `-xerror`, and the decoded duration read from
`-progress` on standard output (no file written). An output that does not decode, whose header
claims more than it holds, or that does not hold what the request asked for fails the job with
`media_check_failed` ([Conversions](../integrators/conversions.md#verification)).

What a conversion request can change in a command is closed: the preset picks one of four fixed
formats, or (since 0.4.0) a `format` one combination of a table in code: its codec, container, sample rate
and bit rate are looked up there, and a request with any other value is refused. The options enter only as validated integers (the stream index, the channel of a
`split` in the `pan` filter, the clip as `-ss` and `-t` with three decimals) or as one of two
fixed filter strings (`loudness`). No request string reaches a codec, a muxer, a filter graph or
an option name.

An edit job (added in 0.2.0, [Edits](../integrators/edits.md)) builds no filter graph from the
request. Its ranges never reach ffmpeg: one run decodes the chosen stream to raw PCM (`-map
0:a:N`, a fixed sample format, rate and channel count from the output's format, for one output per
channel the channel's number in the `pan` filter, a length from the time budget), the worker applies the ranges to the samples itself (silence, the tone, the
fades and the cuts, in Python on a memory map of that file), and a second run encodes the
output from raw PCM. That encode allows only the raw `s16le` and `s32le` demuxers and the
matching PCM decoders, and the file protocol: whatever the client's file holds never reaches
it. The PCM files are adopted without following links (`O_NOFOLLOW`, a regular file with one
link, within the size cap) before the worker reads or writes them. The output is then decoded
once more to PCM (`-xerror`, under the same narrow list as a conversion's check: the output's
own demuxer and decoder) and measured: silence, beep and length
([Edits](../integrators/edits.md#verification)). The decoded PCM of one edit is capped by
`MEDIA_MAX_OUTPUT_BYTES` (a source whose decoded audio would be larger fails with
`media_limit_exceeded`), and the scratch room for it, the output and its checked copy is
checked before the first run. The room checks of every media step are one check
(`media/room.py`), not a reservation: a media daemon runs one job at a time on a scratch volume
of its own.

The processes that start tools are non-dumpable: a process of the same user cannot read their
memory or environment through `/proc` or attach to them.

## The inference worker never runs ffmpeg

The inference worker reads only the prepared audio. Before any sample is decoded it checks the
header: FLAC, 16-bit PCM, 16 kHz, mono. Anything else fails the job with `unsupported_input`.

## Failures

| What happened | Job error |
|---|---|
| The tool crashed on a signal | `unsupported_input` (permanent), logged with the file's sha256 |
| A limit was hit | `media_limit_exceeded` |
| Not a whitelisted container or codec | `format_not_allowed` |
| No audio stream, too many streams, too long, too large | `no_audio_stream`, `too_many_streams`, `duration_too_long`, `file_too_large` |
| A conversion's stream, clip or split the file does not have (added in 0.2.0) | `stream_not_found`, `clip_out_of_range`, `too_many_channels` |
| An edit's range after the end, or too short to measure (added in 0.2.0) | `range_out_of_bounds`, `range_too_short` |
| An output that fails its checks | `media_check_failed` |
| Killed from outside (SIGKILL) | Retried once |

The time budget of a media job never exceeds what the file's size can hold at
`MEDIA_MIN_BITRATE_KBPS` (16), so a small file cannot claim hours of CPU, or have hours of silence
written into a jump of its timestamps. MP3 and the voice codecs (Opus, AMR, GSM) are used below that
rate, so they have lower bounds of their own: 8 kbit/s for MP3; for a voice codec 0.2 kbit/s when the
file states its length and 2 kbit/s when it does not, per channel above two channels. What a file
costs still grows only with its size: 10 KB of Opus get at most 400 seconds of audio, and no file
more than `MEDIA_MAX_DURATION_SECS`. A file whose exact length does not fit is refused right after
the probe. The recognition copy of a transcription is bounded the same way; only a recording without
gaps that really holds more audio is written past it. Before a run, ffprobe lists the times of the
audio's packets (nothing is decoded): when an exact header and that list do not explain why a
recognition copy is longer, the copy without silence is used, or the job fails. The list is read as it
arrives and takes next to no memory: sums are kept, and up to 10,000 gaps (a clip of a file with more is
decoded from the start of the file). It may hold 512 MB and take the time of the run itself. Past that a
conversion or an edit fails with `media_limit_exceeded`, as a wrong length would not be seen; a
transcription goes on without the list and logs a warning.

ffmpeg keeps the silence it writes into one gap in memory. It is never asked to fill further than the
run may write, and when a gap does not fit in `MEDIA_TOOL_MEMORY_MB` the job fails with
`media_limit_exceeded`: ffmpeg itself would go on with a shorter gap and exit with success, so the
runner looks for its message.

Added in 0.2.0 for conversion jobs:

- **An output holds at most the time budget**, plus its tolerance and a second (the
  length in samples and the output size limit are both set from it, not from `MEDIA_MAX_DURATION_SECS`). A header that
  understates the length cannot make ffmpeg write hours; the output then fails its check
  against the header (`media_check_failed`). An output that fills the budget fails the same way,
  whatever the header says, so a recording is never cut silently.
- **The outputs of one job share one allowance:** `MEDIA_MAX_OUTPUT_BYTES` (4 GiB) of output
  in all, and twice one output's wall time. Each output's limits are capped by what is left,
  so `split` into 8 channels cannot multiply them. A job past it fails with
  `media_limit_exceeded`. The scratch room is checked for the input before it is copied, and
  for the planned outputs (at most the allowance, twice: the tool's file and its checked copy)
  before any tool runs.
- **Outputs name no library version** (`-fflags +bitexact -flags:a +bitexact`), and
  filters run on one thread.

| Setting | Default |
|---|---|
| `MEDIA_MAX_INPUT_BYTES` | 2 GB |
| `MEDIA_MAX_DURATION_SECS` | 6 hours |
| `MEDIA_MAX_STREAMS` | 16 |
| `MEDIA_PROBE_TIMEOUT_SECS` | 30 |
| `MEDIA_TOOL_TIMEOUT_SECS`, `MEDIA_TOOL_TIMEOUT_FACTOR` | 60 s plus 0.5 × the duration |
| `MEDIA_TOOL_MEMORY_MB` | 1024 |
| `MEDIA_THREADS` | 2 |
| `MEDIA_MAX_OUTPUT_BYTES` (added in 0.2.0) | 4 GiB, all outputs of one conversion job; the decoded audio of one edit job |

## The container

The compose examples run the media worker:

- as a non-root user, with a read-only root file system, no capabilities and
  `no-new-privileges`;
- with `pids_limit` 64, 1.5 GiB of memory with no extra swap, and one CPU;
- with its scratch directory on a disk volume;
- on a network that holds only PostgreSQL: an `internal` network in the `local` and `gpu-vm`
  examples, an operator-created network (`MEDIA_DB_NETWORK`) in `cpu-server`.

The realtime worker also has a read-only root, a private `/tmp` and a `pids_limit`.

Landlock does not block UDP, Unix sockets with a path, or netlink. Do not mount any socket (the
Docker socket, the PostgreSQL socket directory) into the media or realtime containers, and keep
the media worker on a network with the database only (and the S3 endpoint when you use S3).

## Per run on Linux: the seccomp filter

Added in 0.3.0. After Landlock, the launcher installs a seccomp filter of its own (a short
classic BPF program, no library) with `no_new_privs`, then runs the tool. Landlock does not cover
UDP, Unix sockets with a path or netlink; the filter closes them, and every way to a new process:

- `socket` and `socketpair`: `EACCES`. A tool opens no socket of any family.
- `clone3` and `io_uring_*`: `ENOSYS` (glibc then uses `clone`, which the filter can check).
- `clone`: only a thread (`CLONE_THREAD` and nothing beyond a thread's flags); a process,
  `vfork` or new namespace is `EPERM`. ffmpeg's decoder threads work.
- `fork`, `vfork`; `ptrace`, `process_vm_readv`/`writev`, `kcmp`, `pidfd_*`, `tkill`;
  `setpriority`, `sched_set*`, `ioprio_set`, `migrate_pages`, `move_pages`; `unshare`, `setns`,
  `mount` and the new mount API, `chroot`, `pivot_root`; `bpf`, `perf_event_open`,
  `userfaultfd`, the keyring calls, module and `kexec` calls, `open_by_handle_at`;
  `memfd_create`, `memfd_secret`: `EPERM`.
- `kill`, `tgkill`, `rt_sigqueueinfo` and `rt_tgsigqueueinfo` only to the tool itself;
  `prlimit64` only on itself; `personality` only to read it; `fcntl` not with `F_SETOWN`,
  `F_SETSIG` or `F_SETOWN_EX` (a signal to another process when a pipe becomes ready): else
  `EPERM`.
- Another architecture's calls (32-bit compat, x32) kill the process.
- Everything else is allowed (`execve` of the tool itself included: it comes after the filter).

Filters exist for x86_64 and aarch64. With `MEDIA_SANDBOX=required`, a machine of another
architecture, or a filter the kernel refuses (a container profile that blocks `seccomp(2)`),
stops the run before the tool starts; a process that runs tools checks this at start with the
launcher's self-test (`python -I -S media/launcher.py --self-test`: a Unix and a UDP socket,
`clone3`, `fork` and a queued signal to its parent must all be refused) and refuses to start.
`best_effort` warns and goes on without it.

`make sandbox-test` runs the sandbox tests inside the `api` image (Docker's default seccomp
profile; `SECCOMP=unconfined` without it), as CI does, with
pytest installed at the versions and hashes of `uv.lock` (`tests/sandbox-requirements.txt`): UDP, Unix and netlink sockets fail, `fork`
and `posix_spawn` fail, and ffmpeg decodes with `-threads 2`.

## Checking a deployment

`specivo-speech doctor --process media` (in the media worker's container) reports the sandbox
mode, the kernel's Landlock ABI, the filter's self-test, the ffmpeg version, the network the
process can reach, mounted sockets and the container's own hardening. See
[The doctor command](../operators/doctor.md).

## What's next

- [Models and the overlay](models.md)
- [A job's life](../architecture/job-lifecycle.md): where the media worker sits in a job.
