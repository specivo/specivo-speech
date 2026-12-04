"""Media work: running ffmpeg and ffprobe safely, probing, presets, prepare.

``runner.run_media_tool`` is the only place in the package that starts a process for
media; everything else goes through it (a test enforces this). Media work runs in the
``media`` worker pool; an inference worker only reads the prepared audio.
"""
