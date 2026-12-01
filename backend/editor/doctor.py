"""build-doctor, part 2: the agent consulted when an error survives the known cures.

backend/doctor.py fixes known errors by code inside every build. When a build still fails, and a
developer has already failed on the same error twice (harness), or a one-call patch didn't build
(jnr), the doctor is consulted: one focused call with only the error, the known-errors diagnosis
and the files the error points at (plus App.jsx and site.js, where most cross-file mistakes meet).
It answers with the smallest patch, which is applied and built like any other change.
"""
import logging

from .. import doctor as known, llm
from . import patches, prompts


log = logging.getLogger("vox-build.doctor")

MAX_FILE_CHARS = 9000


def _files_for(files: dict[str, str], error: str) -> dict[str, str]:
    paths = [p for p, _ in known.locations(error) if p in files][:3]
    for extra in ("src/App.jsx", "src/data/site.js"):
        if extra in files and extra not in paths:
            paths.append(extra)
    out, used = {}, 0
    for p in paths:
        if out and used + len(files[p]) > MAX_FILE_CHARS * 2:
            continue
        out[p] = files[p]
        used += len(files[p])
    return out


async def consult(files: dict[str, str], error: str) -> tuple[dict[str, str], str] | None:
    """(fixed files, what it did), or None when the doctor can't produce an applicable fix."""
    shown = _files_for(files, error)
    if not shown:
        return None
    diagnosis = known.diagnose(error)
    system = f"{prompts.soul('doctor')}\n\n{prompts.SITE_RULES}\n\n{prompts.PATCH_PROTOCOL}"
    user = "\n\n".join(p for p in (
        prompts.tree_block(sorted(files)),
        "Files the error points at:\n\n" + prompts.files_block(shown),
        f"The build fails with:\n```\n{error[:2500]}\n```",
        f"Known-errors diagnosis: {diagnosis}" if diagnosis else "",
        "Fix the cause with the smallest patch. Change nothing else.",
    ) if p)
    try:
        raw = await llm.complete(system, user, "doctor", 4000)
        ops = patches.parse_patch(raw, default_path=next(iter(shown)) if len(shown) == 1 else None)
        fixed, _ = patches.apply(files, ops)
    except Exception as e:  # the doctor must never make things worse than the error it was called for
        log.info("build doctor couldn't fix it: %s", e)
        return None
    if fixed == files:
        return None
    return fixed, patches.summary(raw) or "Fixed the build error."
