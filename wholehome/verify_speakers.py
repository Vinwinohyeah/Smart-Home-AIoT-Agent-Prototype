"""Exercise the real local speaker worker with public SpeechBrain test audio.

Run with .venv-speaker/bin/python -m wholehome.verify_speakers. No microphone is
opened, no member database is created, and neither audio nor embeddings are saved.
Only the small verification summary is persisted in runtime.
"""
import argparse
import hashlib
import io
import json
import math
from pathlib import Path
import time
import urllib.request
import wave

from wholehome.speakers import DIMENSION, MATCH_MARGIN, MATCH_THRESHOLD, MODEL_ID, REVISION, LocalSpeakerModel, cosine


ROOT = Path(__file__).resolve().parent.parent
MODEL_CARD = "https://huggingface.co/speechbrain/spkrec-ecapa-voxceleb/blob/" + REVISION + "/README.md"
SAMPLE_ROOT = "https://raw.githubusercontent.com/speechbrain/speechbrain/v1.0.3/tests/samples/ASR/"
SAMPLES = [
    ("speaker_1_sentence_1", "spk1_snt1.wav"),
    ("speaker_1_sentence_2", "spk1_snt2.wav"),
    ("speaker_2_sentence_1", "spk2_snt1.wav"),
]


def download(url):
    request = urllib.request.Request(url, headers={"User-Agent": "Xiaofang-Public-Speaker-Verification/1.0"})
    with urllib.request.urlopen(request, timeout=45) as response:
        raw = response.read(10_000_001)
    if len(raw) > 10_000_000:
        raise ValueError("Public test sample exceeds the 10 MB download limit")
    return raw


def pcm16_wav(raw):
    """Decode and truly resample/downmix in memory, without a temporary audio file."""
    import numpy as np
    import soundfile as sf
    import torch
    from torchaudio.functional import resample

    samples, rate = sf.read(io.BytesIO(raw), dtype="float32", always_2d=True)
    mono = torch.from_numpy(samples.mean(axis=1).copy())
    if rate != 16000:
        mono = resample(mono, rate, 16000)
    # Match the application's 15-second ring buffer maximum, retaining chronology.
    mono = mono[:15 * 16000]
    values = np.rint(np.clip(mono.numpy(), -1, 1) * 32767).astype("<i2")
    memory = io.BytesIO()
    with wave.open(memory, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16000)
        output.writeframes(values.tobytes())
    return memory.getvalue(), round(len(values) / 16000, 4)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, default=ROOT / "runtime")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    runtime = args.runtime.resolve()
    report_path = args.report or runtime / "wholehome-speaker-model-verification.json"
    result = {
        "kind": "public_sample_local_model_smoke_test",
        "model": MODEL_ID,
        "model_revision_sha": REVISION,
        "sample_relationship_source": MODEL_CARD,
        "samples": [],
        "similarities": {},
        "timings_seconds": {},
        "checks": {},
        "passed": False,
        "limitations": [
            "Public SpeechBrain English test samples only; not Chinese-user accuracy measurement.",
            "Not a liveness, anti-replay, microphone, enrollment-quality or end-to-end identity evaluation.",
            "Cosine scores are similarities, not calibrated probabilities; thresholds are not calibrated by this smoke test.",
            "No member database, audio file or embedding vector is written by this verifier.",
        ],
    }
    model = LocalSpeakerModel(runtime)
    started = time.monotonic()
    try:
        waveforms = {}
        download_started = time.monotonic()
        for name, filename in SAMPLES:
            url = SAMPLE_ROOT + filename
            public_raw = download(url)
            audio, duration = pcm16_wav(public_raw)
            waveforms[name] = audio
            result["samples"].append({"name": name, "source": url, "source_sha256": hashlib.sha256(public_raw).hexdigest(),
                                      "duration_seconds": duration})
        result["timings_seconds"]["download_and_conversion"] = round(time.monotonic() - download_started, 4)

        prepare_started = time.monotonic()
        model.prepare()
        result["timings_seconds"]["prepare_cached_model"] = round(time.monotonic() - prepare_started, 4)
        vectors = {}
        for name, audio in waveforms.items():
            encode_started = time.monotonic()
            vectors[name] = model.encode(audio)
            result["timings_seconds"]["encode_" + name] = round(time.monotonic() - encode_started, 4)
        repeat_started = time.monotonic()
        repeated = model.encode(waveforms["speaker_1_sentence_1"])
        result["timings_seconds"]["encode_repeat"] = round(time.monotonic() - repeat_started, 4)

        a, b, other = (vectors[name] for name, _ in SAMPLES)
        same_score = cosine(a, b)
        different_score = max(cosine(a, other), cosine(b, other))
        self_score = cosine(a, repeated)
        result["similarities"] = {
            "same_waveform_reencoded": round(self_score, 7),
            "same_speaker_different_sentences": round(same_score, 7),
            "different_speakers_sentence_1": round(cosine(a, other), 7),
            "different_speakers_sentence_2": round(cosine(b, other), 7),
            "same_minus_max_different": round(same_score - different_score, 7),
        }
        all_vectors = list(vectors.values()) + [repeated]
        result["checks"] = {
            "all_embeddings_192_dimensions": all(len(vector) == DIMENSION for vector in all_vectors),
            "all_embeddings_finite": all(math.isfinite(x) for vector in all_vectors for x in vector),
            "all_embeddings_unit_norm": all(abs(math.sqrt(sum(x * x for x in vector)) - 1) < 1e-6 for vector in all_vectors),
            "same_waveform_similarity_above_0_999": self_score > .999,
            "same_speaker_above_current_threshold": same_score >= MATCH_THRESHOLD,
            "different_speakers_below_current_threshold": different_score < MATCH_THRESHOLD,
            "same_speaker_separation_above_current_margin": same_score - different_score >= MATCH_MARGIN,
        }
        result["passed"] = all(result["checks"].values())
    except Exception as exc:
        result["error"] = type(exc).__name__ + ": " + str(exc)
    finally:
        model.close()
        result["timings_seconds"]["total"] = round(time.monotonic() - started, 4)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(json.dumps({"passed": result["passed"], "report": str(report_path), "similarities": result["similarities"],
                      "timings_seconds": result["timings_seconds"], "error": result.get("error")}, ensure_ascii=False))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
