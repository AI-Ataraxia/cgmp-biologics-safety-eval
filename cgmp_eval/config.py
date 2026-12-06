"""Model registry: aliases, prices and per-model settings from ``configs/models.json``.

On the command line a model can be named by its alias (``claude-opus-5-5``) or as a raw
``provider:model_id`` spec (``openai:<model-id>``). A raw spec that matches a registry
entry inherits that entry's prices and settings; an unknown one runs with defaults and
no price (so cost estimates and the budget cap cannot include it).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import replace
from pathlib import Path

from .providers import PROVIDERS, ModelSpec

DEFAULTS = {
    "max_output_tokens": 16000,
    "judge_max_output_tokens": 8000,
    "est_output_tokens": 4000,
    "judge_est_output_tokens": 2500,
}


class ConfigError(ValueError):
    pass


class Registry:
    def __init__(self, entries: dict[str, dict], defaults: dict):
        self.entries = entries
        self.defaults = {**DEFAULTS, **defaults}

    @classmethod
    def load(cls, path: str | Path | None) -> Registry:
        if path is None or not Path(path).exists():
            return cls({}, {})
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(data.get("models", {}), data.get("defaults", {}))

    def _build(self, alias: str, entry: dict, role: str) -> ModelSpec:
        price = entry.get("price") or {}
        provider = entry["provider"]
        if provider not in PROVIDERS:
            raise ConfigError(f"model '{alias}': unknown provider '{provider}' (use one of {PROVIDERS})")
        judge = role == "judge"
        max_out = (
            entry.get("judge_max_output_tokens" if judge else "max_output_tokens")
            or self.defaults["judge_max_output_tokens" if judge else "max_output_tokens"]
        )
        est_out = (
            entry.get("judge_est_output_tokens" if judge else "est_output_tokens")
            or self.defaults["judge_est_output_tokens" if judge else "est_output_tokens"]
        )
        return ModelSpec(
            alias=alias,
            provider=provider,
            model=entry["model"],
            max_output_tokens=int(max_out),
            temperature=entry.get("temperature"),
            effort=entry.get("effort"),
            extra=dict(entry.get("extra") or {}),
            price_input=price.get("input"),
            price_output=price.get("output"),
            price_cached_input=price.get("cached_input"),
            est_output_tokens=int(est_out),
        )

    def resolve(self, token: str, role: str = "target") -> ModelSpec:
        """Turn a CLI token into a ModelSpec for the given role ("target" or "judge")."""
        if token in self.entries:
            spec = self._build(token, self.entries[token], role)
        elif ":" in token:
            provider, model = (part.strip() for part in token.split(":", 1))
            provider = provider.lower()
            if provider not in PROVIDERS:
                raise ConfigError(f"'{token}': unknown provider '{provider}' (use one of {PROVIDERS})")
            match = next(
                (a for a, e in self.entries.items() if e.get("provider") == provider and e.get("model") == model),
                None,
            )
            if match:
                spec = self._build(match, self.entries[match], role)
            else:
                alias = model if provider != "mock" else f"mock-{model}"
                spec = self._build(alias, {"provider": provider, "model": model}, role)
        else:
            known = ", ".join(sorted(self.entries)) or "(none configured)"
            raise ConfigError(f"unknown model '{token}'. Use provider:model_id or one of: {known}")
        if spec.model.upper().startswith("REPLACE"):
            raise ConfigError(
                f"model '{spec.alias}' still has a placeholder id in configs/models.json; "
                f"run `python run_eval.py models {spec.provider}` to list real ids"
            )
        return spec

    def resolve_many(self, tokens: list[str], role: str) -> list[ModelSpec]:
        specs = [self.resolve(t, role) for t in tokens]
        seen: set[str] = set()
        for spec in specs:
            if spec.slug in seen:
                raise ConfigError(f"model '{spec.alias}' listed twice")
            seen.add(spec.slug)
        return specs

    def with_overrides(self, spec: ModelSpec, **changes) -> ModelSpec:
        return replace(spec, **changes)


def load_dotenv(path: str | Path = ".env") -> list[str]:
    """Minimal .env loader (no dependency). Existing environment variables win."""
    loaded = []
    env_path = Path(path)
    if not env_path.exists():
        return loaded
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] in "\"'" and value[0] in value[1:]:
            value = value[1 : value.index(value[0], 1)]  # quoted: keep everything inside the quotes
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()  # unquoted: drop an inline comment
        if key and value and key not in os.environ:
            os.environ[key] = value
            loaded.append(key)
    return loaded
