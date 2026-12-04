"""A randomly initialised Whisper of a few KB, saved as a Transformers checkpoint (for
the conversion test). No download: the tokenizer is a handful of letters."""

from __future__ import annotations

import json
from pathlib import Path

SPECIALS = [
    "<|endoftext|>",
    "<|startoftranscript|>",
    "<|en|>",
    "<|th|>",
    "<|translate|>",
    "<|transcribe|>",
    "<|startoflm|>",
    "<|startofprev|>",
    "<|nospeech|>",
    "<|notimestamps|>",
]


def write_tiny_whisper(out: Path) -> Path:
    import torch
    from transformers import WhisperConfig, WhisperForConditionalGeneration, WhisperTokenizer

    out.mkdir(parents=True, exist_ok=True)
    letters = [chr(c) for c in range(ord("a"), ord("z") + 1)] + ["Ġ"]
    (out / "vocab.json").write_text(json.dumps({t: i for i, t in enumerate(letters)}))
    (out / "merges.txt").write_text("#version: 0.2\n")
    end = SPECIALS[0]
    tokenizer = WhisperTokenizer(
        str(out / "vocab.json"),
        str(out / "merges.txt"),
        additional_special_tokens=SPECIALS[1:],
        unk_token=end,
        bos_token=end,
        eos_token=end,
        pad_token=end,
    )
    tokenizer.save_pretrained(out)
    end_id = tokenizer.convert_tokens_to_ids(end)
    config = WhisperConfig(
        vocab_size=len(tokenizer),
        d_model=16,
        encoder_layers=1,
        decoder_layers=1,
        encoder_attention_heads=2,
        decoder_attention_heads=2,
        encoder_ffn_dim=16,
        decoder_ffn_dim=16,
        num_mel_bins=80,
        max_source_positions=1500,
        max_target_positions=32,
        decoder_start_token_id=tokenizer.convert_tokens_to_ids("<|startoftranscript|>"),
        eos_token_id=end_id,
        pad_token_id=end_id,
        bos_token_id=end_id,
    )
    torch.manual_seed(0)
    WhisperForConditionalGeneration(config).save_pretrained(out, safe_serialization=True)
    return out
