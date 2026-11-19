"""Local-only embedding worker. Waveforms travel through pipes, never files.

Run in .venv-speaker. Keep the model warm while the application uses its own
small environment. Only public, pinned model weights may be downloaded.
"""
import argparse
import base64
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import wave
from .voice_policy import MAX_AUDIO_BYTES, CAPTURE_MAX_SECONDS, SAMPLE_RATE

MODEL_ID = "speechbrain/spkrec-ecapa-voxceleb"
REVISION = "0f99f2d0ebe89ac095bcc5903c4dd8f72b367286"


def reply(value):
    sys.__stdout__.write(json.dumps(value, allow_nan=False) + "\n")
    sys.__stdout__.flush()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime", required=True)
    args = parser.parse_args()
    root = Path(args.runtime).resolve() / "speaker-model"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.environ.update(HF_HOME=str(root / "cache"), HF_HUB_DISABLE_TELEMETRY="1",
                      HF_HUB_DISABLE_XET="1", DO_NOT_TRACK="1")
    try:
        with contextlib.redirect_stdout(sys.stderr):
            import torch
            from huggingface_hub import snapshot_download
            from speechbrain.inference.classifiers import EncoderClassifier
            torch.set_num_threads(min(4, os.cpu_count() or 1))
            files = ["hyperparams.yaml", "embedding_model.ckpt", "mean_var_norm_emb.ckpt",
                     "classifier.ckpt", "label_encoder.txt"]
            # Prefer the on-disk snapshot; subsequent launches work offline.
            try:
                source = snapshot_download(MODEL_ID, revision=REVISION,
                                           allow_patterns=files, local_files_only=True)
            except Exception:
                source = snapshot_download(MODEL_ID, revision=REVISION,
                                           allow_patterns=files, max_workers=2)
            model = EncoderClassifier.from_hparams(
                source=source, savedir=str(root / "loaded"),
                overrides={"pretrained_path": source}, run_opts={"device": "cpu"})
            model.eval()
        reply({"ready": True, "model": MODEL_ID, "revision": REVISION})
    except Exception as exc:
        reply({"ready": False, "error": str(exc)[:600]})
        return
    for line in sys.stdin:
        try:
            data = json.loads(line)
            raw = base64.b64decode(data["audio_b64"], validate=True)
            if len(raw) > MAX_AUDIO_BYTES:
                raise ValueError("Audio too large")
            with wave.open(io.BytesIO(raw), "rb") as audio:
                if audio.getnchannels() != 1 or audio.getframerate() != 16000 or audio.getsampwidth() != 2:
                    raise ValueError("Expected 16 kHz mono PCM16")
                frames = audio.getnframes()
                if not 1 <= frames <= CAPTURE_MAX_SECONDS * SAMPLE_RATE or audio.getcomptype() != "NONE":
                    raise ValueError("Audio duration or encoding is invalid")
                pcm = audio.readframes(frames)
                if len(pcm) != frames * 2:
                    raise ValueError("Audio is incomplete")
            with contextlib.redirect_stdout(sys.stderr), torch.inference_mode():
                signal = torch.frombuffer(bytearray(pcm), dtype=torch.int16).float().unsqueeze(0) / 32768
                embedding = model.encode_batch(signal).flatten()
                embedding = embedding / embedding.norm().clamp(min=1e-12)
            reply({"embedding": embedding.tolist()})
        except Exception as exc:
            reply({"error": str(exc)[:400]})


if __name__ == "__main__":
    main()
