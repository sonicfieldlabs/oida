from __future__ import annotations

import inspect
import logging
import os
import re
import sys
import threading
import time
from akousma.resource_admission import admitted
from oida.operation_control import checkpoint

from contextlib import contextmanager
from functools import wraps
from pathlib import Path

from oida.config import HF_INSTRUCT_ID, HF_THINKING_ID, OidaConfig
from oida.engine_base import EngineResult, EngineUnavailable, MossEngine
from oida.cpu_sampling import CpuSampler, sample_on_cpu
from oida.recipes import GenerationSettings
from oida import stage_timing
from oida.pass_provenance import WeightHashCache, pass_receipt, weight_inventory
from oida.input_binding import input_array_receipt, binding_for_receipt, verify_input_binding, unknown_binding

LOGGER = logging.getLogger(__name__)

_PINNED_HF_REVISIONS = {
    HF_INSTRUCT_ID: "6907a499dc0e87cc77c8ae0fe23fd0eb5476a02d",
    HF_THINKING_ID: "0099773e141bd410bc698c03c9a029e7c2ec8169",
}
_COMMIT_REVISION_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_HF_REPO_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")


class MpsMossEngine(MossEngine):
    profile = "mac-mps"

    def __init__(
        self, config: OidaConfig, *, lock: threading.Lock | None = None
    ) -> None:
        self.config = config
        from akousma.residency import ResidentPool
        self._resident_pool = ResidentPool("oida")
        self._models: dict[str, object] = {}
        self._weight_provenance: dict[str, dict] = {}
        self._loaded_revisions: dict[str, str | None] = {}
        self._processors: dict[str, object] = {}
        self._model_overrides: dict[str, str] = {}
        self._load_receipts: dict[str, dict] = {}
        data_dir = getattr(config, "data_dir", None)
        self._weight_cache = WeightHashCache(
            Path(data_dir) / "cache" / "weight-inventory.json" if data_dir else None
        )
        self._lock = lock if lock is not None else threading.Lock()
        # The pool can call eviction while holding its own mutex. It must
        # never need the device lock held by a waiter for a reservation.
        self._cache_lock = threading.RLock()
        self._native_decoder = None
        if config.moss_audio_repo:
            src = config.moss_audio_repo
            if str(src) not in sys.path:
                sys.path.insert(0, str(src))

    def _device(self) -> str:
        import torch

        if torch.cuda.is_available():
            return "cuda:0"
        if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
            return "mps"
        return "cpu"

    def _model_id(self, settings: GenerationSettings) -> str:
        if self._roles_overlap() and settings.model_kind in {"thinking", "music", "targeted_relisten"}:
            raise EngineUnavailable("Instruct and Thinking resolve to one checkpoint; qualify distinct roles before a deep-model request")
        return self.model_id_for_kind(settings.model_kind)

    def _roles_overlap(self):
        instruct, thinking = getattr(self.config, "instruct_model", None), getattr(self.config, "thinking_model", None)
        return bool(instruct and thinking and (instruct == thinking or (Path(instruct).is_dir() and Path(thinking).is_dir() and Path(instruct).resolve() == Path(thinking).resolve())))

    def model_id_for_kind(self, model_kind: str) -> str:
        from oida.engine_base import selected_model
        override = selected_model() or self._model_overrides.get(model_kind)
        if override:
            return override
        return (
            self.config.thinking_model
            if model_kind in {"thinking", "music", "targeted_relisten"}
            else self.config.instruct_model
        )

    def _is_thinking_checkpoint(self, model_id: str) -> bool:
        thinking = getattr(self.config, "thinking_model", None)
        if thinking and (model_id == thinking or (Path(str(model_id)).is_dir() and Path(str(thinking)).is_dir()
                                                  and Path(str(model_id)).resolve() == Path(str(thinking)).resolve())):
            return not self._roles_overlap()
        return "thinking" in Path(str(model_id)).name.lower()

    def set_model(self, model_kind: str, model_id: str) -> None:
        if model_kind not in {"instruct", "thinking", "transcription", "music", "targeted_relisten"}:
            raise ValueError(f"unknown model kind: {model_kind}")
        self._model_overrides[model_kind] = model_id

    def ensure_ready(self) -> None:
        """Raise EngineUnavailable if this engine could not serve a pass.

        Cheap: it imports the MOSS modules and touches no weights, so a caller
        can ask "would you work?" without paying for a ten-gigabyte load.
        """
        self._moss_modules()

    def _moss_modules(self):
        from oida.native_decoder import probe

        self._native_decoder = probe()
        if self._native_decoder.get("status") != "supported":
            raise EngineUnavailable("Native TorchCodec/FFmpeg decoder unavailable before model loading (MOSS repository " + str(getattr(self.config, "moss_audio_repo", "unconfigured")) + "; install the moss extras and run the native decoder doctor): " + str(self._native_decoder.get("detail", "No decoder receipt")))
        try:
            from src.audio_io import load_audio
            from src.modeling_moss_audio import MossAudioModel
            from src.processing_moss_audio import MossAudioProcessor
        except Exception as exc:
            repo = self.config.moss_audio_repo
            where = f"looked in {repo}" if repo else "no MOSS-Audio repo is configured"
            raise EngineUnavailable(
                "official MOSS-Audio repo/dependencies are unavailable "
                f"({where}; {type(exc).__name__}: {exc}). Set OIDA_MOSS_AUDIO_REPO "
                "(legacy HMM_/AEAR_ accepted) and install the moss extras."
            ) from exc
        return load_audio, MossAudioModel, MossAudioProcessor

    def _load_pair(self, model_id: str) -> tuple[object, object]:
        if model_id in self._models:
            return self._models[model_id], self._processors[model_id]
        load_audio, MossAudioModel, MossAudioProcessor = self._moss_modules()

        _adapt_moss_generation(MossAudioModel)

        mode = str(getattr(self.config, "resident_mode", "single") or "single").lower()
        if mode == "single":
            self._clear_loaded_models(except_model=None)
        elif mode == "pair":
            keep = {self.config.instruct_model, self.config.thinking_model}
            if model_id not in keep or len(set(self._models) | {model_id}) > 2:
                self._clear_loaded_models(except_models=keep & {model_id})
            else:
                self._clear_loaded_models(except_models=keep)

        model_source, revision = self._resolve_model_source(model_id)
        if revision is not None:
            # Resolve only a pinned local snapshot shared by model and processor.
            from huggingface_hub import snapshot_download
            model_source = snapshot_download(repo_id=model_source, revision=revision,
                local_files_only=True)
        loading = time.perf_counter()
        verification: dict = {}
        weights = weight_inventory(
            Path(model_source), cache=self._weight_cache, verification=verification
        )
        inventory_ms = round((time.perf_counter() - loading) * 1000)
        # Transformers 5 loads checkpoint tensors on a thread pool by default.
        # On macOS/Python 3.13 this can deadlock inside safetensors' PyO3
        # initialization while holding the GIL, leaving the owner unable even
        # to answer health requests. Keep this MPS owner on the synchronous
        # checkpoint path unless the operator explicitly overrides it.
        os.environ.setdefault("HF_DEACTIVATE_ASYNC_LOAD", "1")
        model = MossAudioModel.from_pretrained(
            model_source,
            dtype="auto",
            device_map=self._device(),
            revision=revision,
            local_files_only=True,
            trust_remote_code=False,
            use_safetensors=True,
        )
        model.eval()
        _adapt_moss_whisper_layers(model)
        processor = _load_moss_processor(MossAudioProcessor, model_source, revision=revision)
        # Only locally resolved weight bytes are claimed. Remote cache resolution
        # is deliberately unknown here; an immutable revision is a separate fact.
        if weights.get("status") == "known":
            # Attribute the resident model to the same on-disk inventory that
            # surrounded loading; never relabel a resident model after a file edit.
            # With the cache this re-reads each file's identity on disk, not its bytes:
            # a write during loading changes the identity and forces a fresh hash.
            if weight_inventory(Path(model_source), cache=self._weight_cache) != weights:
                raise EngineUnavailable("Weights changed during model loading")
        self._weight_provenance[model_id] = weights
        self._load_receipts[model_id] = {
            "load_ms": round((time.perf_counter() - loading) * 1000),
            "inventory_ms": inventory_ms,
            "weights_verification": verification or None,
        }
        self._loaded_revisions[model_id] = revision or getattr(getattr(model, "config", None), "_commit_hash", None)
        self._models[model_id] = model
        self._processors[model_id] = processor
        return model, processor

    def _resolve_model_source(self, model_id: str) -> tuple[str, str | None]:
        path = Path(model_id).expanduser()
        if path.exists():
            return str(path), None
        if path.is_absolute() or model_id.startswith((".", "~")):
            raise EngineUnavailable(f"MOSS-Audio local model path is not available: {path}")
        source = model_id
        revision = _PINNED_HF_REVISIONS.get(source)
        if revision is None and "@" in model_id:
            source, revision = model_id.rsplit("@", 1)
        if (
            _HF_REPO_ID_RE.fullmatch(source) is None
            or revision is None
            or _COMMIT_REVISION_RE.fullmatch(revision) is None
        ):
            raise EngineUnavailable(
                "Remote MOSS models require an immutable commit revision: use repository@<40-character-commit>."
            )
        LOGGER.info(
            "Looking for a provisioned local snapshot of %s at %.12s.",
            source,
            revision,
        )
        return source, revision.lower()

    def _kind_of_loaded(self, model_id: str, requested_kind: str) -> tuple[str, str]:
        """The kind of the model actually loaded, and how that was established.

        Found by qualifying MOSS-Audio-4B-Thinking for the first time (G7). A
        request that selects the model by id rather than by kind leaves
        ``settings.model_kind`` at its default of "instruct", and the receipt then
        recorded the right weights beside the wrong kind — a record asserting that
        a listening used the instruct model when it used the thinking one.

        The weights are the ground truth here, so the kind is derived from the
        model actually loaded and the requested kind is kept beside it when the
        two disagree. Nothing is silently corrected: a disagreement is recorded,
        because it usually means a caller asked for something it did not get.
        """
        thinking = str(getattr(self.config, "thinking_model", "") or "")
        instruct = str(getattr(self.config, "instruct_model", "") or "")
        if self._roles_overlap() and str(model_id) in {thinking, instruct}:
            name = Path(model_id).name.lower()
            if "instruct" in name:
                return "instruct", "loaded_model; configured roles overlap; checkpoint name identifies Instruct"
            if "thinking" in name:
                return "thinking", "loaded_model; configured roles overlap; checkpoint name identifies Thinking"
            raise EngineUnavailable("Ambiguous checkpoint role; configure distinct identifiable model paths")
        if thinking and str(model_id) == thinking:
            actual = "thinking"
        elif instruct and str(model_id) == instruct:
            actual = "instruct"
        else:
            # An override or an unknown path: the request is the only thing that
            # says what this was meant to be, and it says so as a request.
            return requested_kind, "requested; the loaded model is not a configured pair member"
        if actual == requested_kind:
            return actual, "loaded_model"
        return actual, f"loaded_model; the request asked for {requested_kind!r}"

    def _input_receipt(self, model_id, model_kind, raw_audio, rate):
        kind, kind_basis = self._kind_of_loaded(model_id, model_kind)
        return pass_receipt(model=model_id, provider="local-moss", model_kind=kind,
            model_kind_basis=kind_basis,
            revision=self._loaded_revisions.get(model_id),
            revision_basis="loaded_model" if self._loaded_revisions.get(model_id) else "unknown",
            weights=self._weight_provenance.get(model_id),
            effective_input=input_array_receipt(raw_audio, rate))

    def prepare_input_binding(self, audio_path: str, model_kind: str = "instruct") -> dict:
        # Preparation never loads weights or changes residency. The same loader
        # and receipt constructor are used by generate under this model lock.
        with self._locked_until_deadline(), self._cache_lock:
            model_id = self.model_id_for_kind(model_kind)
            if model_id not in self._models or model_id not in self._processors:
                return unknown_binding("Selected local model is not loaded")
            try:
                from src.audio_io import load_audio
            except ImportError:
                return unknown_binding("Loaded adapter audio preprocessing is unavailable")
            rate = int(self._processors[model_id].config.mel_sr)
            raw_audio = load_audio(str(Path(audio_path)), sample_rate=rate)
            return binding_for_receipt(self._input_receipt(model_id, model_kind, raw_audio, rate))

    @contextmanager
    def _locked_until_deadline(self):
        """Hold the model lock, waiting no longer than the caller's deadline.

        Found at runtime on 24 September: a listening whose deadline was six seconds away
        waited 31 s here, behind another listening, because preparation took this lock
        without a bound before generate's own bounded wait was ever reached.
        """
        from oida.operation_control import DeadlineReached, current_deadline

        deadline = current_deadline()
        waiting = time.perf_counter()
        remaining = None if deadline is None else deadline - time.time()
        if remaining is None:
            self._lock.acquire()
        elif remaining <= 0 or not self._lock.acquire(timeout=remaining):
            raise DeadlineReached(
                "operation deadline reached while waiting for the audio model; nothing was generated"
            )
        try:
            yield round((time.perf_counter() - waiting) * 1000)
        finally:
            self._lock.release()

    def _resident(self, model_id):
        import hashlib
        public_id = "moss-" + hashlib.sha256(model_id.encode()).hexdigest()[:16]

        def evict():
            with self._cache_lock:
                self._clear_loaded_models(except_models=set(self._models) - {model_id})

        return self._resident_pool.use(public_id, 16384, unload=evict, checkpoint=checkpoint)

    @admitted("oida", checkpoint=lambda *a, **k: checkpoint())
    def prewarm(self, model_kind: str = "instruct") -> None:
        model_id = self.model_id_for_kind(model_kind)
        with self._locked_until_deadline(), self._resident(model_id), self._cache_lock:
            self._load_pair(model_id)

    def is_resident(self, model_id: str) -> bool:
        with self._cache_lock:
            return model_id in self._models and model_id in self._processors

    def peek_resident(self, model_id: str) -> bool | None:
        """Keep DAW discovery responsive during a load or inference."""
        if not self._cache_lock.acquire(blocking=False):
            return None
        try:
            return self.is_resident(model_id)
        finally:
            self._cache_lock.release()

    def runtime_status(self) -> dict[str, object]:
        device = None
        try:
            device = self._device()
        except Exception:
            pass
        return {
            "profile": self.profile,
            # list() snapshots the keys so a concurrent _load_pair cannot
            # mutate the dict mid-iteration (without blocking on the load lock)
            "loaded_models": [Path(model_id).name for model_id in list(self._models)],
            "device": device,
            "thinking_budget_supported": True,
            "native_decoder": getattr(self, "_native_decoder", None),
            "role_ambiguity": self._roles_overlap(),
            "assignments": {
                "instruct": Path(self.model_id_for_kind("instruct")).name,
                "thinking": Path(self.model_id_for_kind("thinking")).name,
                "transcription": Path(self.model_id_for_kind("transcription")).name,
                "music": Path(self.model_id_for_kind("music")).name,
                "targeted_relisten": Path(self.model_id_for_kind("targeted_relisten")).name,
            },
        }

    def _clear_loaded_models(
        self,
        except_model: str | None = None,
        *,
        except_models: set[str] | None = None,
    ) -> None:
        with self._cache_lock:
            self._clear_cache(except_model, except_models)

    def _clear_cache(self, except_model, except_models):
        keep = set(except_models) if except_models is not None else set()
        if except_model is not None:
            keep.add(except_model)
        if not self._models or set(self._models) <= keep:
            return
        self._models = {key: value for key, value in self._models.items() if key in keep}
        self._processors = {key: value for key, value in self._processors.items() if key in keep}
        self._weight_provenance = {key: value for key, value in self._weight_provenance.items() if key in keep}
        self._loaded_revisions = {key: value for key, value in self._loaded_revisions.items() if key in keep}
        self._load_receipts = {key: value for key, value in self._load_receipts.items() if key in keep}
        try:
            import gc
            import torch

            gc.collect()
            if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
                torch.mps.empty_cache()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass

    @admitted("oida", checkpoint=lambda *a, **k: checkpoint())
    def generate(
        self,
        audio_path: str,
        prompt: str,
        settings: GenerationSettings,
        thinking_budget: int | None = None,
    ) -> EngineResult:
        if thinking_budget is not None and thinking_budget < 0:
            raise ValueError("thinking_budget must be greater than or equal to zero")
        if thinking_budget is not None and not self._is_thinking_checkpoint(self._model_id(settings)):
            # Only a Thinking checkpoint has reasoning to close; a budget elsewhere is refused
            # rather than silently ignored.
            raise EngineUnavailable(
                "a thinking budget applies only to a Thinking checkpoint in the embedded Transformers runtime"
            )
        try:
            import torch
            from src.audio_io import load_audio
        except Exception as exc:
            raise EngineUnavailable("MOSS-Audio runtime dependencies are unavailable") from exc

        from oida.operation_control import DeadlineReached, current_deadline

        model_id = self._model_id(settings)
        deadline = current_deadline()
        # Acquire the shared device before reserving memory. A caller that times
        # out never enters the pool or runs synchronous eviction on a busy device.
        with self._locked_until_deadline() as wait_ms, self._resident(model_id), self._cache_lock:
            cold = model_id not in self._models
            loading = time.perf_counter()
            model, processor = self._load_pair(model_id)
            load_ms = round((time.perf_counter() - loading) * 1000)
            start = time.perf_counter()
            raw_audio = load_audio(str(Path(audio_path)), sample_rate=processor.config.mel_sr)
            rate = int(processor.config.mel_sr)
            provenance = self._input_receipt(model_id, settings.model_kind, raw_audio, rate)
            binding = verify_input_binding(provenance, requested_kind=settings.model_kind)
            provenance["input_binding_id"] = binding["binding_id"]
            inputs = processor(text=prompt, audios=[raw_audio], return_tensors="pt")
            inputs = inputs.to(model.device)
            if inputs.get("audio_data") is not None:
                inputs["audio_data"] = inputs["audio_data"].to(model.dtype)
            inputs["audio_input_mask"] = inputs["input_ids"] == processor.audio_token_id
            do_sample = settings.temperature > 0
            generation_kwargs = {
                "max_new_tokens": settings.max_new_tokens,
                "do_sample": do_sample,
                "num_beams": 1,
                "pad_token_id": processor.tokenizer.eos_token_id,
                "use_cache": True,
                "remove_invalid_values": True,
                "renormalize_logits": True,
            }
            if do_sample:
                generation_kwargs.update(
                    {
                        "temperature": settings.temperature,
                        "top_p": settings.top_p,
                        "top_k": settings.top_k,
                    }
                )
            thinking = self._is_thinking_checkpoint(model_id)
            budget, budget_source, closer = None, None, None
            watchers = []
            if thinking:
                # A Thinking checkpoint opens its reasoning in the prompt. Without a close it can
                # spend every token on reasoning and never answer; the budget closes it in time.
                room = max(0, settings.max_new_tokens - ANSWER_RESERVE_TOKENS)
                if thinking_budget is not None:
                    budget, budget_source = int(thinking_budget), "caller"
                elif settings.thinking_budget is not None:
                    # A listening's own budget (pass limits) applies wherever a Thinking checkpoint
                    # hears a pass, and never takes the whole pass: the answer keeps its reserve.
                    budget = min(int(settings.thinking_budget), room)
                    budget_source = "listening" if budget == settings.thinking_budget else "listening_clamped"
                else:
                    budget, budget_source = room, "default"
                if budget >= settings.max_new_tokens:
                    raise ValueError("thinking_budget must leave room for an answer within max_new_tokens")
                encode = getattr(processor.tokenizer, "encode", None)
                if callable(encode):
                    closer = ThinkingBudget(
                        int(inputs["input_ids"].shape[1]),
                        budget,
                        encode(THINK_CLOSE, add_special_tokens=False),
                        encode("</think>", add_special_tokens=False),
                    )
                    watchers.append(closer)
                else:
                    budget_source = "unavailable"
            pool = MetalPool.watching(model, torch)
            if pool is not None:
                watchers.append(pool)
            sampler = None
            if do_sample and sample_on_cpu(model):
                # torch.multinomial on mps can return a token of zero probability. The token is
                # drawn on the CPU instead, by the last processor, and the generation runs
                # greedily over the one token it leaves.
                sampler = CpuSampler(
                    torch, temperature=settings.temperature, top_k=settings.top_k, top_p=settings.top_p
                )
                watchers.append(sampler)
                generation_kwargs["do_sample"] = False
                for name in ("temperature", "top_p", "top_k"):
                    generation_kwargs.pop(name, None)
            if watchers:
                from transformers import LogitsProcessorList

                generation_kwargs["logits_processor"] = LogitsProcessorList(watchers)
            looping = None
            if os.environ.get("OIDA_REPETITION_STOP", "1") != "0":
                # A plain list: generate() merges it into its own stopping criteria.
                looping = RepetitionStop(int(inputs["input_ids"].shape[1]))
                generation_kwargs["stopping_criteria"] = [looping]
            if deadline is not None:
                remaining = deadline - time.time()
                if remaining < 1:
                    raise DeadlineReached(
                        "operation deadline reached before generation; nothing was generated"
                    )
                # transformers stops generating once this much wall time has passed.
                generation_kwargs["max_time"] = remaining
            memory_at_start = host_memory()
            generating = time.perf_counter()
            try:
                with torch.no_grad():
                    out = model.generate(
                        **inputs,
                        **generation_kwargs,
                    )
                # Only the new ids are needed from here on.
                new_ids = out[0, inputs["input_ids"].shape[1] :]
            finally:
                out = inputs = None
                if pool is not None:
                    pool.finish()
            generated = int(new_ids.shape[0])
            eos = processor.tokenizer.eos_token_id
            if generated and int(new_ids[-1]) == eos:
                stop = "eos"
            elif looping is not None and looping.period is not None:
                stop = "repetition"
            elif generated >= settings.max_new_tokens:
                stop = "max_new_tokens"
            elif deadline is not None and time.time() >= deadline - 0.25:
                stop = "deadline"
            else:
                stop = "other"
            loaded = self._load_receipts.get(model_id) or {}
            provenance["generation"] = {
                "engine_wait_ms": wait_ms,
                # A cold pass loaded its model first; the load is not generation time.
                "cold_load": cold,
                "load_ms": load_ms if cold else 0,
                **({"inventory_ms": loaded.get("inventory_ms")} if cold else {}),
                "preprocess_ms": round((generating - start) * 1000),
                "generate_ms": round((time.perf_counter() - generating) * 1000),
                "new_tokens": generated,
                "max_new_tokens": settings.max_new_tokens,
                # Who set the limit: the recipe, or the listening's own ceiling (pass limits).
                "max_new_tokens_source": settings.limit_source,
                "stop_reason": stop,
                **({"repetition_period": looping.period} if stop == "repetition" else {}),
                "deadline_bound": deadline is not None,
                **(
                    {"thinking_budget": {"tokens": budget, "source": budget_source,
                                         "forced_close": bool(closer and closer.forced)}}
                    if budget is not None
                    else {}
                ),
                **(
                    {"host_memory": {"start": memory_at_start, "end": host_memory()}}
                    if memory_at_start
                    else {}
                ),
                **({"metal_memory": pool.receipt()} if pool is not None else {}),
                # Where each token was drawn, when the pass sampled.
                **({"sampled_on": "cpu" if sampler is not None else str(model.device)} if do_sample else {}),
            }
            if cold and loaded.get("weights_verification"):
                provenance["weights_verification"] = loaded["weights_verification"]
            if cold:
                stage_timing.record("model_load", load_ms)
            stage_timing.record("generate", provenance["generation"]["generate_ms"])
            if stop == "deadline":
                raise DeadlineReached(
                    "operation deadline reached during generation; the partial output was discarded"
                )
            text = _safe_decode(processor, new_ids)
            wall_ms = round((time.perf_counter() - start) * 1000)
        reasoning_trace, answer = split_reasoning(text, thinking=thinking, stop=stop)
        return EngineResult(
            text=answer,
            model=model_id,
            profile=self.profile,
            settings=settings,
            reasoning_trace=reasoning_trace,
            wall_ms=wall_ms,
            pass_provenance=[provenance],
        )


def host_memory() -> dict | None:
    """The machine's memory state around a pass, for reading a slow one afterwards.

    A pass on 24 September ran at 0.6 tokens/s and nothing retained could say why. That
    evening this Mac had 38.7 GB of 39.9 GB of swap in use, and a second, long-running
    MOSS process held 25 GB; the Testing owner's own model was mostly compressed. Swap,
    available memory and the kernel's pressure level (1 normal, 2 warning, 4 critical)
    are cheap to read and name no content.
    """
    try:
        import psutil

        virtual, swap = psutil.virtual_memory(), psutil.swap_memory()
        value = {
            "available_mb": round(virtual.available / 2**20),
            "swap_used_mb": round(swap.used / 2**20),
        }
    except Exception:
        return None
    if sys.platform == "darwin":
        try:
            import subprocess

            level = subprocess.run(
                ["sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
                capture_output=True, text=True, timeout=1,
            ).stdout.strip()
            if level.isdigit():
                value["pressure_level"] = int(level)
        except (OSError, subprocess.SubprocessError):
            pass
    return value


def _safe_decode(processor, token_ids) -> str:
    """Decode generated ids, tolerating ids outside the text vocabulary.

    On some inputs MOSS emits audio/special ids the base tokenizer cannot map;
    convert_ids_to_tokens then yields None entries and the plain decode joins
    them into a TypeError. Filter those out instead of failing the listen.
    """
    try:
        return processor.decode(token_ids, skip_special_tokens=True)
    except TypeError:
        tokenizer = getattr(processor, "_base_tokenizer", None) or getattr(processor, "tokenizer", None)
        if tokenizer is None:
            raise
        ids = token_ids.tolist() if hasattr(token_ids, "tolist") else list(token_ids)
        tokens = tokenizer.convert_ids_to_tokens(ids, skip_special_tokens=True)
        return tokenizer.convert_tokens_to_string([token for token in tokens if isinstance(token, str)]).strip()


def _adapt_whisper_encoder_layer(layer) -> None:
    """Accept MOSS-Audio's removed, always-null ``layer_head_mask`` argument."""
    forward = layer.forward
    if getattr(forward, "_oida_moss_compat", False):
        return
    if "layer_head_mask" in inspect.signature(forward).parameters:
        return

    @wraps(forward)
    def compatible_forward(*args, layer_head_mask=None, **kwargs):
        if layer_head_mask is not None:
            raise ValueError("Transformers 5 no longer supports Whisper layer head masks")
        result = forward(*args, **kwargs)
        return result if isinstance(result, (tuple, list)) else (result,)

    compatible_forward._oida_moss_compat = True  # type: ignore[attr-defined]
    layer.forward = compatible_forward


def _adapt_moss_whisper_layers(model) -> None:
    audio_encoder = getattr(model, "audio_encoder", None)
    for layer in getattr(audio_encoder, "layers", ()):
        _adapt_whisper_encoder_layer(layer)


def _adapt_moss_generation(model_cls: type) -> None:
    """Keep the audio context in the decode cache without replaying the audio."""
    prepare = model_cls.prepare_inputs_for_generation
    if getattr(prepare, "_oida_moss_compat", False):
        return
    parameters = inspect.signature(prepare).parameters
    legacy_cache = "past_key_values" in parameters and "cache" not in parameters

    @wraps(prepare)
    def compatible_prepare(self, input_ids, *args, **kwargs):
        # Transformers 5 passes cache=, which legacy MOSS silently drops in **kwargs.
        # After prefill each step receives just one token and needs that history.
        if legacy_cache and not args and kwargs.get("past_key_values") is None and "cache" in kwargs:
            kwargs["past_key_values"] = kwargs.pop("cache")
        model_inputs = prepare(self, input_ids, *args, **kwargs)
        audio_input_mask = kwargs.get("audio_input_mask")
        if (
            audio_input_mask is not None
            and input_ids is not None
            and input_ids.shape[-1] > audio_input_mask.shape[-1]
        ):
            model_inputs.pop("inputs_embeds", None)
            model_inputs["input_ids"] = input_ids[:, -1:]
            position_ids = model_inputs.get("position_ids")
            if position_ids is not None:
                model_inputs["position_ids"] = position_ids[:, -1:]
            model_inputs["audio_data"] = None
            model_inputs["audio_input_mask"] = None
            model_inputs["audio_data_seqlens"] = None
        return model_inputs

    compatible_prepare._oida_moss_compat = True  # type: ignore[attr-defined]
    model_cls.prepare_inputs_for_generation = compatible_prepare


def _load_moss_processor(processor_cls: type, model_id: str, *, revision: str | None):
    """Load the standard tokenizer without executing checkpoint Python code."""
    from transformers import Qwen2Tokenizer

    tokenizer = Qwen2Tokenizer.from_pretrained(model_id, revision=revision, local_files_only=True)
    return processor_cls(tokenizer, enable_time_marker=True)


#: Megabytes the Metal allocator's pool may grow during one generation before it is released.
POOL_HEADROOM_MB = 2048
# The first torch on which the release during a generation was verified (see MetalPool.watching).
POOL_RELEASE_SINCE = (2, 13)


def _torch_release(torch) -> tuple[int, int]:
    """torch's major and minor version; (0, 0) when it cannot be read."""
    parts = str(getattr(torch, "__version__", "")).split("+")[0].split(".")
    try:
        return int(parts[0]), int(parts[1])
    except (IndexError, ValueError):
        return 0, 0


class MetalPool:
    """Keep the MPS allocator's cached buffers from growing through a generation.

    Each decoding step grows the key-value cache by one token, so every step frees buffers a
    little too small for the next. PyTorch's MPS allocator keeps freed buffers in its pool until
    its low watermark, 1.4 times Metal's recommended working set by default: about 37.5 GB on a
    32 GB Apple silicon computer. Measured on 11 November 2026 with one 10.4 GB checkpoint: the
    driver's memory passed 26 GB after 400 new tokens and stopped at 37.5 GB after 600, the
    computer swapped 12 GB, and the passes that followed ran at 1 to 3 tokens a second.

    This watcher sits among the logits processors, where it sees every step and changes no
    score. When the driver's memory exceeds its level at the start of the generation by the
    headroom, it empties the cache; when the generation ends it empties it again. At 400 tokens
    that held the peak 2 GB above the model with no loss of speed. `OIDA_MPS_POOL_HEADROOM_MB`
    sets the headroom; 0 leaves the allocator alone. Before torch 2.13 the allocator is left alone
    whatever the headroom.
    """

    def __init__(self, mps, headroom_mb: int):
        self.mps = mps
        self.headroom = headroom_mb * 2**20
        self.start = self.peak = self.end = int(mps.driver_allocated_memory())
        self.releases = 0

    @classmethod
    def watching(cls, model, torch):
        device = str(getattr(model, "device", ""))
        if not device.startswith("mps"):
            return None
        if _torch_release(torch) < POOL_RELEASE_SINCE:
            # torch 2.10.0, measured 12 November 2026: emptying the cache during a generation
            # turned every answer to a prompt over about 2,300 characters into unrelated tokens
            # (11 of 11), and none without the release. torch 2.13.0 showed none in either case.
            return None
        raw = os.getenv("OIDA_MPS_POOL_HEADROOM_MB", "").strip()
        try:
            headroom = int(raw) if raw else POOL_HEADROOM_MB
        except ValueError:
            headroom = POOL_HEADROOM_MB
        if headroom <= 0:
            return None
        try:
            torch.mps.empty_cache()
            return cls(torch.mps, headroom)
        except Exception:
            return None

    def __call__(self, input_ids, scores):
        held = int(self.mps.driver_allocated_memory())
        if held > self.peak:
            self.peak = held
        if held > self.start + self.headroom:
            self.mps.empty_cache()
            self.releases += 1
        return scores

    def finish(self) -> None:
        try:
            import gc

            gc.collect()
            self.mps.empty_cache()
            self.end = int(self.mps.driver_allocated_memory())
        except Exception:
            pass

    def receipt(self) -> dict:
        return {
            "headroom_mb": round(self.headroom / 2**20),
            "driver_start_mb": round(self.start / 2**20),
            "driver_peak_mb": round(self.peak / 2**20),
            "driver_end_mb": round(self.end / 2**20),
            "releases": self.releases,
        }


#: Tokens kept for the answer when a Thinking pass gets no explicit budget.
ANSWER_RESERVE_TOKENS = 256
THINK_OPEN = "<think>"
THINK_CLOSE = "\n</think>\n\n"


def repeating_tail(ids: list[int], *, min_tokens: int = 48, max_period: int = 64, min_repeats: int = 3) -> int | None:
    """The period of a loop the text has fallen into, or None.

    A tail counts as a loop when its last ``period`` tokens repeat back to back at least
    ``min_repeats`` times and over at least ``min_tokens`` tokens: "a soft hum, a soft hum, a soft
    hum…" or one line written again and again. A list, a chorus or a measured value said twice does
    not reach that length."""
    for period in range(1, max_period + 1):
        repeats = max(min_repeats, -(-min_tokens // period))
        span = period * repeats
        if len(ids) < span:
            continue
        unit = ids[-period:]
        if ids[-span:] == unit * repeats:
            return period
    return None


class RepetitionStop:
    """End a pass whose text has fallen into a loop, instead of letting it run to its token limit.

    A return that loops is declined by the sanity check afterwards anyway; stopping it early saves
    the time and keeps every token it wrote. It looks every ``every`` new tokens."""

    def __init__(self, prompt_length: int, *, every: int = 8, **limits):
        self.prompt_length = prompt_length
        self.every = every
        self.limits = limits
        self.period: int | None = None

    def __call__(self, input_ids, scores, **kwargs):
        import torch

        new = int(input_ids.shape[1]) - self.prompt_length
        if self.period is None and new > 0 and new % self.every == 0:
            tail = input_ids[0, max(self.prompt_length, int(input_ids.shape[1]) - 256) :].tolist()
            self.period = repeating_tail(tail, **self.limits)
        return torch.full((input_ids.shape[0],), self.period is not None, dtype=torch.bool, device=input_ids.device)


class ThinkingBudget:
    """Close a Thinking checkpoint's reasoning after ``budget`` new tokens, then let it answer.

    The embedded Transformers runtime has no SGLang logit processor; this one does the same job.
    Once the budget is spent and the reasoning is still open, it forces the closing tokens one at
    a time; after the close it leaves the model alone.
    """

    def __init__(self, prompt_length: int, budget: int, close_ids: list[int], end_ids: list[int] | None = None):
        if not close_ids:
            raise ValueError("the reasoning close does not tokenize")
        self.prompt_length = prompt_length
        self.budget = budget
        self.close_ids = list(close_ids)
        # The bare end tag, however the model spaced it, counts as a close of its own.
        self.end_ids = list(end_ids or close_ids)
        self.forced = False
        self.closed = False

    def _forced_prefix(self, new: list[int]) -> int:
        for k in range(min(len(self.close_ids), len(new)), 0, -1):
            if new[-k:] == self.close_ids[:k]:
                return k
        return 0

    def __call__(self, input_ids, scores):
        if self.closed:
            return scores
        new = input_ids[0, self.prompt_length :].tolist()
        if len(new) < self.budget and not self.forced:
            return scores
        if self.forced and new[-len(self.close_ids) :] == self.close_ids:
            self.closed = True
            return scores
        if not self.forced and self._closed(new):
            self.closed = True
            return scores
        if self.forced and self.close_ids[-1] in new and self._forced_prefix(new) == 0:
            self.closed = True
            return scores
        k = self._forced_prefix(new)
        if k >= len(self.close_ids):
            self.closed = True
            return scores
        self.forced = True
        target = self.close_ids[k]
        masked = scores.new_full(scores.shape, float("-inf"))
        masked[:, target] = 0.0
        return masked

    def _closed(self, new: list[int]) -> bool:
        n = len(self.end_ids)
        return any(new[i : i + n] == self.end_ids for i in range(0, max(0, len(new) - n) + 1))


def split_reasoning(text: str, *, thinking: bool = False, stop: str | None = None) -> tuple[str | None, str]:
    """Separate a reasoning trace from the answer.

    MOSS Thinking opens ``<think>`` in its prompt, so its output usually holds only the close.
    The answer is what follows the last ``</think>``. A Thinking pass that never closed its
    reasoning reached no answer: its text is the trace and the answer is empty, rather than the
    trace standing in for an answer.
    """
    end_tag = "</think>"
    if end_tag in text:
        head, _, answer = text.rpartition(end_tag)
        reasoning = head.split(THINK_OPEN, 1)[-1].strip()
        return reasoning or None, answer.replace(THINK_OPEN, "").strip()
    if THINK_OPEN in text or (thinking and stop in {"max_new_tokens", "repetition"}):
        return text.split(THINK_OPEN, 1)[-1].strip() or None, ""
    return None, text.strip()
