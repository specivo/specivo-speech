"""``python -m specivo_speech``: the same as the ``specivo-speech`` command."""

import sys

from specivo_speech.cli.main import main

sys.exit(main())
