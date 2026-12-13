"""Recognising who speaks to the hub (people.py), from their voice.

Only for the hub's own microphone: phones and watches already say who they
are. A recognised speaker *owns what they add* (a bucket list item added at
the hub becomes theirs, shared), but recognition never unlocks anything
private — a voice can be imitated, and the hub's speaker is heard by the room.

Learning a voice happens at the hub itself, so the profile matches the
microphone it is compared against: from their own device a person taps
"Teach PAL my voice", PAL asks them (on the hub's speaker) to talk for a
while, and every human utterance in that window feeds their profile instead
of being treated as a request.

Profiles are speaker embeddings (resemblyzer, already used to tell PAL's own
voice from people's), averaged over what they said; stored in
runtime/voice_profiles.json (0600). Removing a person removes their profile.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time

import numpy as np

log = logging.getLogger("hal.voice_id")

MIN_UTTERANCE_S = 1.2        # shorter clips embed poorly
ENROLL_WINDOW_S = 75
ENOUGH_S = 20.0              # seconds of speech for a usable profile
MATCH = 0.80                 # cosine similarity to call it a match…
MARGIN = 0.05                # …clearly ahead of the next person


def default_path() -> str:
    from .hermes_agent import runtime_dir
    return os.path.join(runtime_dir(), "voice_profiles.json")


class Voices:
    def __init__(self, path: str | None = None, encoder=None):
        self.path = path or default_path()
        self.encoder = encoder           # fn(audio16k: np.ndarray) -> np.ndarray | None
        self.profiles: dict[str, dict] = self._load()
        self.enrolling: dict | None = None   # {person, until, seconds}

    # ---- storage ---------------------------------------------------------------------
    def _load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            return {k: v for k, v in data.items() if isinstance(v, dict) and isinstance(v.get("emb"), list)}
        except FileNotFoundError:
            return {}
        except Exception as e:
            log.warning(f"voice profiles unreadable ({e}); starting empty")
            return {}

    def _save(self) -> None:
        d = os.path.dirname(self.path) or "."
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".voices.", dir=d)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.profiles, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    # ---- profiles ---------------------------------------------------------------------
    def status(self, pid: str) -> dict:
        p = self.profiles.get(pid) or {}
        e = self.enrolling if (self.enrolling and self.enrolling["person"] == pid
                               and self.enrolling["until"] > time.time()) else None
        return {"seconds": round(float(p.get("seconds", 0)), 1), "ready": self.ready(pid),
                "learning": bool(e), "learning_until": e["until"] if e else None,
                "learning_seconds": round(e["seconds"], 1) if e else 0}

    def ready(self, pid: str) -> bool:
        return float((self.profiles.get(pid) or {}).get("seconds", 0)) >= ENOUGH_S

    def forget(self, pid: str) -> None:
        if self.profiles.pop(pid, None) is not None:
            self._save()
        if self.enrolling and self.enrolling["person"] == pid:
            self.enrolling = None

    def forget_missing(self, live_pids) -> None:
        live = set(live_pids)
        gone = [p for p in self.profiles if p not in live]
        for p in gone:
            del self.profiles[p]
        if gone:
            self._save()

    def start(self, pid: str, window_s: float = ENROLL_WINDOW_S) -> None:
        self.enrolling = {"person": pid, "until": time.time() + window_s, "seconds": 0.0}

    def stop(self) -> None:
        self.enrolling = None

    def _add(self, pid: str, emb: np.ndarray, seconds: float) -> None:
        p = self.profiles.get(pid)
        emb = emb / (np.linalg.norm(emb) or 1.0)
        if p is None:
            self.profiles[pid] = {"emb": emb.tolist(), "seconds": seconds, "updated": time.time()}
        else:
            old = np.asarray(p["emb"], dtype=np.float32)
            w_old, w_new = float(p.get("seconds", 1.0)), seconds
            mix = (old * w_old + emb * w_new) / (w_old + w_new)
            p["emb"] = (mix / (np.linalg.norm(mix) or 1.0)).tolist()
            p["seconds"] = w_old + w_new
            p["updated"] = time.time()
        self._save()

    def match(self, emb: np.ndarray) -> str | None:
        """The person whose ready profile `emb` clearly matches, else None."""
        emb = emb / (np.linalg.norm(emb) or 1.0)
        scores = sorted(((float(np.dot(emb, np.asarray(p["emb"], dtype=np.float32))), pid)
                         for pid, p in self.profiles.items() if self.ready(pid)), reverse=True)
        if not scores or scores[0][0] < MATCH:
            return None
        if len(scores) > 1 and scores[0][0] - scores[1][0] < MARGIN:
            return None
        return scores[0][1]

    # ---- the hub's utterances -----------------------------------------------------------
    def hear(self, audio16k: np.ndarray) -> tuple[str | None, bool]:
        """One human utterance from the hub → (who said it | None, consumed).
        `consumed` = it went into someone's voice lesson (not a request)."""
        seconds = len(audio16k) / 16000.0
        learning = self.enrolling if (self.enrolling and self.enrolling["until"] > time.time()) else None
        if self.enrolling and not learning:
            self.enrolling = None
        if not learning and not any(self.ready(p) for p in self.profiles):
            return None, False
        if seconds < MIN_UTTERANCE_S or self.encoder is None:
            return None, bool(learning)
        try:
            emb = self.encoder(audio16k)
        except Exception as e:
            log.warning(f"voice embedding failed: {e}")
            return None, bool(learning)
        if emb is None:
            return None, bool(learning)
        emb = np.asarray(emb, dtype=np.float32)
        if learning:
            self._add(learning["person"], emb, seconds)
            learning["seconds"] += seconds
            log.info(f"voice lesson: +{seconds:.1f}s ({learning['seconds']:.0f}s this time)")
            return None, True
        return self.match(emb), False


def encoder_from(pipeline):
    """fn(audio16k) → embedding, from the pipeline's speaker encoder."""
    def enc(audio):
        f = getattr(pipeline, "speaker_filter", None)
        e = f._get_encoder() if f is not None else None
        return None if e is None else e.embed_utterance(audio)
    return enc
