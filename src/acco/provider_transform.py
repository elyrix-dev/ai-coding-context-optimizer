"""Provider-request transformation with recovery, schema, and prefix accounting."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from .context_budget import ContextBudgetPlan, plan_context_budget
from .cache_ttl import learned_ttl_seconds
from .context_router import route_context
from .efficiency.store import append_event
from .estimate import estimate_tokens
from .prefix_cache import (
    PrefixPlan,
    conversation_epoch_key,
    observe_prefix,
    stable_prefix_fingerprint,
)
from .provider_cache import (
    apply_provider_cache_plan,
    plan_provider_cache,
    record_cache_plan,
)
from .output_holdout import apply_output_holdout, holdout_epoch_key
from .provider_cost import (
    PROVIDER_MODEL_ROUTING_MODES,
    apply_calibrated_provider_route,
    deduplicate_provider_history,
)
from .provider_boundary import (
    ProviderRequestProfile,
    detect_provider_request,
    ToolText,
    tool_texts,
    latest_user_text,
)
from .recovery import RecoveryCapacityError, RecoveryStore
from .tool_schema import compress_tool_catalog


@dataclass(frozen=True)
class ProviderTransformResult:
    """Describe one local provider-request optimization pass."""

    body: dict
    changed: bool
    original_tokens: int
    output_tokens: int
    recovery_handles: tuple[str, ...]
    schema_recovery_handle: str | None
    prefix: PrefixPlan
    profile: ProviderRequestProfile
    transformed_segments: int = 0
    deduplicated_segments: int = 0
    estimated_duplicate_tokens_saved: int = 0
    model_routing: dict[str, Any] | None = None
    context_budget: dict[str, Any] | None = None
    cache_plan: dict[str, Any] | None = None
    output_holdout: dict[str, Any] | None = None

    def metadata(self) -> dict:
        """Return request transformation metadata without request content."""
        return {
            "changed": self.changed,
            "original_tokens": self.original_tokens,
            "output_tokens": self.output_tokens,
            "token_reduction": (
                max(0.0, 1.0 - self.output_tokens / self.original_tokens)
                if self.original_tokens else 0.0
            ),
            "recovery_handles": list(self.recovery_handles),
            "schema_recovery_handle": self.schema_recovery_handle,
            "prefix": self.prefix.to_dict(),
            "request": self.profile.to_dict(),
            "transformed_segments": self.transformed_segments,
            "deduplicated_segments": self.deduplicated_segments,
            "estimated_duplicate_tokens_saved": self.estimated_duplicate_tokens_saved,
            "model_routing": self.model_routing or {
                "mode": "off",
                "evaluated": False,
                "applied": False,
            },
            "context_budget": self.context_budget,
            "cache_plan": self.cache_plan,
            "output_holdout": self.output_holdout,
            "policy": "retrieval-first-historical-only",
        }


def _json_tokens(value: Any) -> int:
    """Estimate tokens in compact JSON serialization."""
    return estimate_tokens(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _provider_context_budget(
    body: dict,
    profile: ProviderRequestProfile,
    *,
    total_tokens: int | None,
    refs: list[ToolText],
) -> tuple[ContextBudgetPlan | None, list[int], int]:
    """Plan provider-side schema/tool slices from observed request demand."""
    if total_tokens is None:
        return None, [], 0
    segments = [estimate_tokens(ref.text) for ref in refs]
    schema_tokens = (
        _json_tokens(body["tools"])
        if isinstance(body.get("tools"), list)
        else 0
    )
    observed = {
        "tool_results": sum(segments),
        "schemas": schema_tokens,
    }
    plan = plan_context_budget(
        latest_user_text(body, profile),
        total_tokens=total_tokens,
        observed_tokens=observed,
    )
    return plan, segments, schema_tokens


def _compress_tool_text(
    text: str,
    *,
    query: str,
    recovery: RecoveryStore,
    min_tokens: int,
    tool_key: str = "provider-tool-result",
) -> tuple[str, str | None]:
    """Route one large historical tool-result string through exact recovery."""
    if estimate_tokens(text) < min_tokens:
        return text, None
    result = route_context(
        text,
        query=query,
        recovery=recovery,
        command="provider-tool-result",
        max_lines=100,
        min_reduction=0.08,
        tool_key=tool_key,
    )
    return (
        result.text,
        result.recovery_handle if result.changed else None,
    )


def transform_provider_request(
    root: Path,
    provider: str,
    body: dict,
    *,
    request_path: str = "",
    compress_schemas: bool = True,
    compress_tool_results: bool = True,
    deduplicate_history: bool = True,
    tool_result_min_tokens: int = 800,
    recovery_capacity_bytes: int = 512 * 1024 * 1024,
    prefix_tracking: bool = True,
    model_routing_mode: str = "off",
    model_routing_calibration_file: str = ".acco.routing-calibration.json",
    model_routing_min_savings: float = 0.05,
    live_zone: bool = True,
    context_budget_total_tokens: int | None = None,
    provider_cache_mode: str = "plan",
    provider_cache_expected_reuses: int = 2,
    output_holdout_enabled: bool = False,
    output_holdout_control_rate: float = 0.10,
    output_holdout_mode: str = "normal",
    output_holdout_calibration_file: str = ".acco.output-calibration.json",
) -> ProviderTransformResult:
    """Optimize historical provider context while leaving current task/source intact."""
    if not isinstance(body, dict):
        raise ValueError("provider request body must be a JSON object")
    profile = detect_provider_request(provider, body, path=request_path)
    # A JSON request has independent occurrences even when a Python caller
    # reused the same dict for several messages. deepcopy preserves aliases,
    # so replacing a duplicate there could also erase the first occurrence.
    wire = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    original_tokens = estimate_tokens(wire)
    transformed = json.loads(wire)
    del wire
    recovery = RecoveryStore(root, capacity_bytes=recovery_capacity_bytes)
    refs = list(tool_texts(transformed, profile))
    handles: list[str] = []
    schema_handle = None
    transformed_segments = 0
    deduplicated_segments = 0
    duplicate_tokens_saved = 0
    routing_metadata: dict[str, Any] = {
        "mode": str(model_routing_mode or "off").strip().lower(),
        "evaluated": False,
        "applied": False,
    }
    context_plan, tool_segment_tokens, schema_tokens = _provider_context_budget(
        body,
        profile,
        total_tokens=context_budget_total_tokens,
        refs=refs,
    )
    effective_tool_result_min_tokens = tool_result_min_tokens
    compress_schema_for_budget = True
    compress_tools_for_budget = True
    if context_plan is not None:
        schema_budget = context_plan.tokens_for("schemas")
        tool_budget = context_plan.tokens_for("tool_results")
        compress_schema_for_budget = schema_tokens > schema_budget
        total_tool_tokens = sum(tool_segment_tokens)
        compress_tools_for_budget = total_tool_tokens > tool_budget
        if compress_tools_for_budget and tool_segment_tokens:
            target_per_segment = max(
                120,
                tool_budget // len(tool_segment_tokens),
            )
            effective_tool_result_min_tokens = min(
                tool_result_min_tokens,
                target_per_segment,
            )

    normalized_routing_mode = str(model_routing_mode or "off").strip().lower()
    if normalized_routing_mode not in PROVIDER_MODEL_ROUTING_MODES:
        raise ValueError(
            "provider model routing mode must be one of: "
            + ", ".join(PROVIDER_MODEL_ROUTING_MODES)
        )
    if not 0 <= model_routing_min_savings <= 1:
        raise ValueError("model_routing_min_savings must be between 0 and 1")
    cache_mode = str(provider_cache_mode or "off").strip().lower()
    if cache_mode not in {"off", "plan", "apply"}:
        raise ValueError("provider_cache_mode must be one of: off, plan, apply")
    if isinstance(provider_cache_expected_reuses, bool) or int(provider_cache_expected_reuses) < 0:
        raise ValueError("provider_cache_expected_reuses must be nonnegative")

    try:
        history = deduplicate_provider_history(
            transformed,
            profile,
            recovery=recovery,
            min_tokens=effective_tool_result_min_tokens,
            # Recompute in request order. Appending a turn cannot change an
            # earlier duplicate into a full result or disable later savings.
            enabled=deduplicate_history,
            refs=refs,
        )
        if history.segments:
            handles.extend(history.recovery_handles)
            deduplicated_segments = history.segments
            duplicate_tokens_saved = history.estimated_tokens_saved

        if (
            compress_schemas
            and compress_schema_for_budget
            and isinstance(transformed.get("tools"), list)
        ):
            schema = compress_tool_catalog(
                transformed["tools"],
                recovery=recovery,
                min_reduction=0.02,
            )
            if schema.changed:
                transformed["tools"] = schema.value
                schema_handle = schema.recovery_handle

        if compress_tool_results and compress_tools_for_budget:
            query = "" if live_zone else latest_user_text(transformed, profile)
            for ref in refs:
                if ref.protected:
                    continue
                candidate, handle = _compress_tool_text(
                    ref.text, query=query, recovery=recovery,
                    min_tokens=effective_tool_result_min_tokens, tool_key=ref.name,
                )
                if handle:
                    ref.replace(candidate)
                    handles.append(handle)
                    transformed_segments += 1
    except RecoveryCapacityError:
        transformed = deepcopy(body)
        handles = []
        schema_handle = None
        transformed_segments = 0
        deduplicated_segments = 0
        duplicate_tokens_saved = 0

    routing_metadata = apply_calibrated_provider_route(
        root,
        transformed,
        profile,
        prompt=latest_user_text(transformed, profile),
        input_tokens=original_tokens,
        mode=normalized_routing_mode,
        calibration_file=model_routing_calibration_file,
        min_savings=model_routing_min_savings,
    )

    cache_metadata: dict[str, Any] | None = None
    cache_applied = False
    if cache_mode != "off":
        fingerprint, tokens, size, components = stable_prefix_fingerprint(transformed)
        epoch = conversation_epoch_key(body)
        provisional_prefix = PrefixPlan(
            fingerprint=fingerprint,
            stable_tokens=tokens,
            stable_bytes=size,
            components=components,
            previous_fingerprint=None,
            reused=False,
            epoch_key=epoch,
        )
        cache_plan = plan_provider_cache(
            profile.provider,
            provisional_prefix,
            model=(
                str(transformed.get("model"))
                if isinstance(transformed.get("model"), str)
                else None
            ),
            expected_reuses=int(provider_cache_expected_reuses),
        )
        record_cache_plan(root, cache_plan)
        cache_metadata = cache_plan.to_dict()
        cache_metadata["mode"] = cache_mode
        cache_metadata["learned_ttl_seconds"] = learned_ttl_seconds(
            root,
            profile.provider,
            str(transformed.get("model")) if transformed.get("model") else None,
        )
        if cache_mode == "apply":
            transformed, cache_applied, apply_reason = apply_provider_cache_plan(
                transformed,
                cache_plan,
            )
            cache_metadata["applied"] = cache_applied
            cache_metadata["apply_reason"] = apply_reason
        else:
            cache_metadata["applied"] = False
            cache_metadata["apply_reason"] = "plan_only"

    output_holdout = apply_output_holdout(
        root,
        transformed,
        profile,
        prompt=latest_user_text(transformed, profile),
        epoch_key=holdout_epoch_key(body, profile),
        enabled=bool(output_holdout_enabled),
        control_rate=float(output_holdout_control_rate),
        mode=output_holdout_mode,
        calibration_file=output_holdout_calibration_file,
    )
    output_holdout_metadata = output_holdout.to_dict()

    output_tokens = _json_tokens(transformed)
    routing_applied = bool(routing_metadata.get("applied"))
    changed = (
        transformed != body
        and (
            output_tokens < original_tokens
            or routing_applied
            or cache_applied
            or output_holdout.applied
        )
    )
    if not changed:
        transformed = deepcopy(body)
        handles = []
        schema_handle = None
        transformed_segments = 0
        deduplicated_segments = 0
        duplicate_tokens_saved = 0
        output_tokens = original_tokens
    elif duplicate_tokens_saved > 0:
        try:
            append_event(
                root,
                {
                    "kind": "saving",
                    "feature": "provider_history_dedup",
                    "estimated_tokens_saved": duplicate_tokens_saved,
                    "segments": deduplicated_segments,
                    "provider": profile.provider,
                },
            )
        except OSError:
            pass

    prefix_provider = profile.provider
    if prefix_tracking:
        prefix = observe_prefix(
            root,
            prefix_provider,
            transformed,
            source_body=body,
        )
    else:
        fingerprint, tokens, size, components = stable_prefix_fingerprint(
            transformed
        )
        prefix = PrefixPlan(
            fingerprint=fingerprint,
            stable_tokens=tokens,
            stable_bytes=size,
            components=components,
            previous_fingerprint=None,
            reused=False,
            epoch_key=conversation_epoch_key(body),
        )
    return ProviderTransformResult(
        body=transformed,
        changed=changed,
        original_tokens=original_tokens,
        output_tokens=output_tokens,
        recovery_handles=tuple(dict.fromkeys(handles)),
        schema_recovery_handle=schema_handle,
        prefix=prefix,
        profile=profile,
        transformed_segments=transformed_segments,
        deduplicated_segments=deduplicated_segments,
        estimated_duplicate_tokens_saved=duplicate_tokens_saved,
        model_routing=routing_metadata,
        context_budget=context_plan.to_dict() if context_plan is not None else None,
        cache_plan=cache_metadata,
        output_holdout=output_holdout_metadata,
    )
