"""H3 Refine Conditioning — reuse an H3 conditioning on an upscaled latent for a refine pass.

**Why reusing it as-is crashes.** H3's packed layout gives keyframe condition rows the *target's*
spatial grid: `PackedLayout` allocates `latent_t * frame_rows` rows per keyframe, with
`frame_rows` taken from the latent being sampled. The keyframe latents were encoded once, at the
first pass's canvas. Upscale the latent, reuse the conditioning, and the layout reserves rows for
the new size while `_cond_video_rows` fills them from the old one — `shape mismatch ... cannot be
broadcast to indexing result` in `_embed_and_pack`.

**Why resizing the keyframes is not the fix.** Condition rows run at `VISUAL_COND_TIMESTEP`
(0.999): the model reads them as clean ground truth and copies the anchored frame from them almost
verbatim. An interpolated VAE latent is not the latent of an upscaled picture — it is off the
decoder's manifold — so the anchored frame (frame 0, for a first frame or a carried tail) came out
wrecked while the rest of the clip, upscaled by the learned latent upscaler, was fine.

**So the refine pass drops them.** Everything the keyframes enforced is already in the upscaled
draft. What is dropped is only the DiT rows: the keyframe pictures stay in the text embedding as
their `<Picture i>` blocks, audio guides (sound carry, music track, a carried tail's sound) keep
their `audio_latent` — audio rows have no spatial size — and `minimax_refs` pass through, since
reference blocks carry their own `latent_h`/`latent_w` and never depended on the target's grid.
When the latent was not resized the conditioning is returned untouched.
"""

from __future__ import annotations

from comfy_api.latest import io

from .._base import CATEGORY, PackNode


def _latent_hw(samples: dict) -> tuple[int, int]:
    latent = samples["samples"]
    video = latent.unbind()[0] if getattr(latent, "is_nested", False) else latent
    if video.ndim != 5:
        raise ValueError(f"expected a video latent [B, C, T, H, W], got {tuple(video.shape)}")
    # the DiT pads h/w up to its 2x2 patch, and the layout is built on the padded grid
    h, w = video.shape[-2], video.shape[-1]
    return (h + 1) // 2 * 2, (w + 1) // 2 * 2


def strip_video_keyframes(keyframes, height: int, width: int):
    """`(keyframes, dropped_count)` without video latents that do not fit `height` x `width`.

    An entry left with nothing (no audio either) goes; one that still carries audio stays.
    """
    out, dropped = [], 0
    for kf in keyframes or []:
        latent = kf.get("latent")
        if latent is None or tuple(latent.shape[-2:]) == (height, width):
            out.append(kf)
            continue
        dropped += 1
        entry = {k: v for k, v in kf.items() if k != "latent"}
        if entry.get("audio_latent") is not None:
            out.append(entry)
    return out, dropped


def refine_conditioning(conditioning, height: int, width: int):
    """`(conditioning, dropped_count)`; entries without keyframes are returned as they were."""
    out, total = [], 0
    for embed, values in conditioning:
        keyframes = values.get("minimax_keyframes")
        if not keyframes:
            out.append([embed, values])
            continue
        kept, n = strip_video_keyframes(keyframes, height, width)
        if not n:
            out.append([embed, values])
            continue
        total += n
        values = {k: v for k, v in values.items() if k != "minimax_keyframes"}
        if kept:
            values["minimax_keyframes"] = kept
        out.append([embed, values])
    return out, total


class H3RefineConditioning(PackNode):
    CATEGORY = f"{CATEGORY}/Latent"

    @classmethod
    def define_schema(cls):
        return cls.make_schema(
            node_id="H3RefineConditioning",
            display_name="H3 Refine Conditioning",
            description="Lets a second sampler on an upscaled latent reuse the first pass's H3 "
            "conditioning (H3 Studio's positive, or H3 Encode's). Drops the keyframe video "
            "latents, which no longer fit and which the upscaled draft already carries; the "
            "prompt, references and audio guides pass through.",
            inputs=[
                io.Conditioning.Input("positive"),
                io.Latent.Input("samples", tooltip="The latent the next sampler will run on."),
            ],
            outputs=[io.Conditioning.Output(display_name="positive")],
            is_experimental=True,
        )

    @classmethod
    def execute(cls, positive, samples) -> io.NodeOutput:
        height, width = _latent_hw(samples)
        out, _ = refine_conditioning(positive, height, width)
        return io.NodeOutput(out)
